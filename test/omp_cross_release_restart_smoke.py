"""Seed an ordinary OMP session with historical CCB source and reopen it with the worktree."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tarfile
from time import monotonic
from types import SimpleNamespace
import uuid

from omp_legacy_restart_smoke import LegacyRestart
from omp_legacy_worker_restart_smoke import LegacyWorkerRestart
from omp_worker_fixture import REPO, WORKER, isolated_run
from provider_backends.omp.interactive_residency import exited
from provider_backends.residency.transport import process
from storage.atomic import atomic_write_json


class CrossReleaseRestart(LegacyRestart):
    source_ref = 'v8.7.26'
    source_is_worker = False

    def mount(self, *, start=True):
        if start and self.app is None:
            return self._mount_source_version()
        return super().mount(start=start)

    def _mount_source_version(self):
        from ccbd.socket_client import CcbdClient, CcbdClientError
        from provider_core.pathing import session_filename_for_agent
        from storage.paths import PathLayout

        self.environment()
        os.environ.pop('CCB_TMUX_SOCKET_PATH', None)
        os.environ.update(OMP_SKIP_SETUP='1', CCB_RICH_AUTO_START='0')
        code = self.root / 'prior-ccb'
        code.mkdir()
        commit = subprocess.check_output(
            ['git', 'rev-parse', '--verify', f'{self.source_ref}^{{commit}}'], cwd=REPO, text=True, timeout=4,
        ).strip()
        with subprocess.Popen(['git', 'archive', '--format=tar', commit], cwd=REPO, stdout=subprocess.PIPE) as archive:
            with tarfile.open(fileobj=archive.stdout, mode='r|') as stream:
                stream.extractall(code, filter='data')
            assert archive.wait(timeout=5) == 0
        version = (code / 'VERSION').read_text().strip()
        self.stage(f'source CCB {version} {commit[:10]}')
        if version == '8.7.26':
            config = self.root / '.ccb/ccb.config'
            config.write_text(config.read_text().split('\n[residency]\n', 1)[0])
        layout = PathLayout(self.root)
        self.app = SimpleNamespace(paths=layout, project_id=layout.project_id)
        self.sock = str(layout.ccbd_tmux_socket_path)
        assert Path(self.sock).is_relative_to(self.root)
        self.base = ['tmux', '-f', '/dev/null', '-S', self.sock]
        self.workers = {}
        source_log = self.root / 'historical-ccbd.log'
        with source_log.open('w') as log:
            proc = subprocess.Popen(
                [sys.executable, '-c',
                 'import signal\n'
                 'from pathlib import Path\n'
                 'from ccbd.app import CcbdApp\n'
                 'from project_command_trust import approve_project_commands\n'
                 'approve_project_commands(Path.cwd())\n'
                 'app = CcbdApp(Path.cwd())\n'
                 'signal.signal(signal.SIGTERM, lambda *_: app.request_shutdown())\n'
                 'app.serve_forever(poll_interval=0.04)\n'],
                cwd=self.root, stdout=log, stderr=log, env=dict(os.environ, PYTHONPATH=str(code / 'lib')),
            )
        self.thread = ProcessHandle(proc)
        self.client = CcbdClient(layout.ccbd_socket_path, timeout_s=30)

        def mounted():
            if proc.poll() is not None:
                raise RuntimeError(source_log.read_text()[-3000:])
            try:
                return self.client.ping('ccbd')['diagnostics']['startup_stage'] == 'mounted'
            except (CcbdClientError, KeyError, OSError):
                return False

        self.wait('source CCB mounted', mounted)
        result = self.client.request('start', {'restore': True, 'auto_permission': getattr(self, 'auto_permission', False)})
        assert set(result['started']) == set(self.names), result
        for name in self.names:
            sidecar = layout.ccb_dir / session_filename_for_agent(self.provider, name)
            launch = json.loads(sidecar.read_bytes())
            assert launch.get('tmux_socket_path') == self.sock
            self.panes[name] = pane = launch['pane_id']
            self.launches[name] = launch['ccb_session_id']
            if self.provider == 'omp':
                self.events[name] = Path(launch['omp_completion_event_log'])
            self.owners[name] = int(self.tmux('display-message', '-p', '-t', pane, '#{pane_pid}'))
        launch = self.launch_record()
        assert ('omp_worker_mode' in launch or 'ccb_worker_mode' in launch) == self.source_is_worker

    def stop_project(self, native_pid=None):
        if not isinstance(self.thread, ProcessHandle):
            return super().stop_project(native_pid)
        identities = [(pid, process(pid)[1]) for pid in {self.owners[WORKER], native_pid} if pid is not None]
        stopped = self.client.request('stop-all', {'force': False})
        assert stopped['state'] == 'unmounted' and not stopped.get('unsettled_workers'), stopped

        def namespace_retired():
            panes = subprocess.run(
                [*self.base, 'list-panes', '-a', '-F', '#{@ccb_project_id}'], text=True,
                capture_output=True, timeout=4, check=False,
            )
            return self.app.project_id not in panes.stdout.splitlines() and exited(identities)

        self.wait('source CCB retired its project namespace and provider processes', namespace_retired)
        self.thread.stop()
        assert self.thread.proc.returncode == 0
        self.thread = None

    def unmount(self):
        if isinstance(self.thread, ProcessHandle):
            self.thread.stop()
            self.thread = None
        else:
            super().unmount()


class CrossReleaseWorkerProbe(CrossReleaseRestart, LegacyWorkerRestart):
    """Identify what a historical stop actually retained for an OMP worker."""

    source_is_worker = True
    stop_asleep = False
    migrate = False
    stale_runtime = False

    def run(self):
        from provider_backends.residency.worker_handoff import handoff_path

        self.write_legacy_config()
        sources = self.seed_provider_source()
        try:
            self.mount()
            self.wait('historical worker editor ready', self.ready_session)
            seed = 'historical-worker-context-cedar-river'
            first = self.loop.expect(WORKER, seed, kind='direct', hold=0)
            self.type(WORKER, seed)
            self.press(WORKER, 'Enter')
            self.wait('historical worker model completed', lambda: first.state == 'done')
            original = self.wait('historical worker context persisted', lambda: self.persisted(seed))
            quiet_until = monotonic() + 1
            self.wait('historical worker stayed idle after its first turn',
                      lambda: self.ready_session() and monotonic() >= quiet_until)
            if self.stop_asleep:
                result = self.manual('sleep', WORKER)
                assert result['last_result'] == 'ok', result
            layout = self.app.paths
            runtime_path = layout.agent_runtime_path(WORKER)
            prior_runtime = json.loads(runtime_path.read_bytes())
            self.stop_project(None if self.stop_asleep else original['pid'])
            if self.stale_runtime:
                # A historical heartbeat sometimes wrote this mounted row over
                # the stopped row. The shutdown and namespace records survived.
                assert prior_runtime['desired_state'] == 'mounted' and prior_runtime['pane_id']
                atomic_write_json(runtime_path, prior_runtime)
            launch = self.launch_record()
            restored = self.restore_binding()
            runtime = json.loads(runtime_path.read_bytes())
            report = json.loads(layout.ccbd_shutdown_report_path.read_bytes())
            namespace = json.loads(layout.ccbd_state_path.read_bytes())
            native_path = Path(original['session_file'])
            assert native_path.is_relative_to(self.root) and seed in native_path.read_text()
            print(json.dumps({
                'initially_asleep': self.stop_asleep,
                'worker_handoff_receipt': handoff_path(layout, WORKER, 'omp').is_file(),
                'worker_hibernation_record': (layout.agent_dir(WORKER) / 'hibernation.json').is_file(),
                'worker_guard': (layout.agent_provider_state_dir(WORKER, 'omp') / 'residency-guard.json').is_file(),
                'bound_native_id': launch.get('omp_session_id') == original['session_id'],
                'bound_native_transcript': launch.get('omp_session_path') == str(native_path),
                'native_transcript_retained': True,
                'derived_native_binding': restored['omp_resume_status'],
                'derived_binding_source': restored.get('omp_resume_binding_source'),
                'derived_exact_native_id': restored.get('omp_resume_session_id') == original['session_id'],
                'runtime_state': runtime.get('state'),
                'runtime_desired_state': runtime.get('desired_state'),
                'runtime_has_pane': bool(runtime.get('pane_id')),
                'runtime_has_live_ref': bool(runtime.get('runtime_ref')),
                'shutdown_report_status': report.get('status'),
                'shutdown_report_trigger': report.get('trigger'),
                'shutdown_forced': report.get('forced'),
                'shutdown_lists_worker': WORKER in report.get('stopped_agents', []),
                'namespace_last_destroy_reason': namespace.get('last_destroy_reason'),
                'namespace_attachable': namespace.get('ui_attachable'),
            }), flush=True)
            if self.stale_runtime:
                from agents.config_loader_runtime.residency_history import retired_omp_worker_stop

                report_path = layout.ccbd_shutdown_report_path
                atomic_write_json(report_path, {**report, 'forced': True})
                try:
                    assert not retired_omp_worker_stop(layout, WORKER, launch, runtime)
                finally:
                    atomic_write_json(report_path, report)
            if self.migrate:
                self.verify_migration(original, seed)
            assert all(self.file_fingerprint(path) == fingerprint for path, fingerprint in sources.items())
        finally:
            self.unmount()
            self.cleanup()


    def verify_migration(self, original, marker):
        from ccbd.supervision.recovery_transitions import RECOVERY_STABILITY_WINDOW_S

        (self.root / '.ccb/ccb.config').write_text(self.auto_config)
        self.mount()
        launch = self.launch_record()
        assert not launch.get('omp_worker_signature') and launch['omp_native_residency'] is True
        assert launch.get('omp_resume_status') == 'exact_session_selected'
        assert launch['omp_session_id'] == original['session_id']
        opened = self.wait('historical worker reopened its native session',
                           lambda: self.ready_session(previous_pid=original['pid']))
        assert opened['session_id'] == original['session_id']
        self.wait('historical worker original conversation rendered', lambda: marker in self.screen())
        self.wait('migrated OMP editor settled for native sleep', self.ready_to_sleep,
                  timeout=RECOVERY_STABILITY_WINDOW_S + 30)
        slept = self.manual('sleep', WORKER)
        assert slept['last_result'] == 'ok', slept
        assert self.checkpoint(WORKER)['checkpoint']['session_id'] == original['session_id']
        token = 'historical-worker-ask-' + uuid.uuid4().hex
        turn = self.loop.expect(WORKER, token, hold=0)
        self.ask(token)
        self.wait('historical worker ask reached original native session', lambda: turn.state == 'done')
        assert marker in turn.primary.shape.raw
        self.wait('historical worker ask completed', lambda: any(
            job.request.body == token and job.status.value == 'completed'
            for job in self.app.dispatcher._job_store.list_agent(WORKER)
        ))
        assert [item.turn.marker for item in self.loop.history(WORKER, 'task')] == [token]
        assert self.native(WORKER)['session_id'] == original['session_id']


class ProcessHandle:
    def __init__(self, proc):
        self.proc = proc

    def join(self, timeout):
        self.proc.wait(timeout=timeout)

    def is_alive(self):
        return self.proc.poll() is None

    def stop(self):
        if self.is_alive():
            self.proc.terminate()
        self.join(10)


if __name__ == '__main__':
    args = sys.argv[1:]
    for arg in args[:]:
        if arg.startswith('--from='):
            CrossReleaseRestart.source_ref = arg.split('=', 1)[1]
            args.remove(arg)
    fixture = CrossReleaseRestart
    if '--worker' in args or '--sleeping-worker' in args:
        fixture = CrossReleaseWorkerProbe
        fixture.stop_asleep = '--sleeping-worker' in args
    CrossReleaseWorkerProbe.migrate = '--migrate-worker' in args
    CrossReleaseWorkerProbe.stale_runtime = '--stale-worker-runtime' in args
    worker_args = {'--worker', '--sleeping-worker', '--migrate-worker', '--stale-worker-runtime'}
    isolated_run(fixture, [arg for arg in args if arg not in worker_args])
