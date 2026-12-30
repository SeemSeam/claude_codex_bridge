"""Ordinary OMP pane residency against a real native TUI and loopback model."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import subprocess
import threading
import uuid

from omp_worker_fixture import OMP_CONFIG, WORKER, Fixture, digest, isolated_run


_STYLES = re.compile(r'\x1b\[([0-9;]*)m')


def visible_cells(screen):
    """Compare the OMP fixture's printed cells, ignoring tmux's implicit blank padding."""
    colors = {}
    attributes = set()
    rows = []
    for line in screen.split('\n'):
        cells = []
        for index, part in enumerate(_STYLES.split(line)):
            if index % 2 == 0:
                for char in part:
                    fg = colors.get(38) if char != ' ' or attributes else None
                    cells.append((char, fg, colors.get(48), frozenset(attributes)))
                continue
            codes = iter(int(code or '0') for code in part.split(';'))
            for code in codes:
                if code == 0:
                    colors.clear()
                    attributes.clear()
                elif code in (38, 48):
                    kind = next(codes)
                    assert kind in (2, 5)
                    colors[code] = kind, tuple(next(codes) for _ in range(3 if kind == 2 else 1))
                elif code in (39, 49):
                    colors.pop(code - 1, None)
                elif 30 <= code <= 37 or 90 <= code <= 97:
                    colors[38] = code
                elif 40 <= code <= 47 or 100 <= code <= 107:
                    colors[48] = code
                elif 1 <= code <= 9:
                    attributes.add(code)
                elif 22 <= code <= 29:
                    attributes.discard(code - 20)
                    if code == 22:
                        attributes.discard(1)
                else:
                    raise AssertionError(f'unexpected fixture SGR parameter {code}')
        while cells and cells[-1] == (' ', None, None, frozenset()):
            cells.pop()
        rows.append(cells)
    return rows


class Interactive(Fixture):
    """Panel sleep and automatic demand wake leave the ordinary OMP session intact."""

    script = Path(__file__)
    provider = 'omp'

    def __init__(self, root, loop):
        super().__init__(root, loop, idle=3600)

    def settings(self, n):
        env, args = super().settings(n)
        if n == WORKER:
            env.pop('CCB_OMP_WORKER')
        return env, [*args, '--no-title']

    def write_config(self, *, seed_ordinary_record=True):
        super().write_config()
        from storage.paths import PathLayout
        from storage.atomic import atomic_write_json

        extension = self.root / 'local.ts'
        extension.write_text(extension.read_text().replace('"openai-complet"', '"openai-completions"'))
        if seed_ordinary_record:
            # The existing ordinary launch record keeps this Agent on its pane route.
            atomic_write_json(PathLayout(self.root).agent_spec_path(WORKER), {'provider': 'omp', 'env': {}})

    def mount(self, *, start=True):
        from ccbd.app import CcbdApp
        from ccbd.socket_client import CcbdClient, CcbdClientError

        self.environment()
        os.environ.pop('CCB_TMUX_SOCKET_PATH', None)
        os.environ.update(OMP_SKIP_SETUP='1', CCB_RICH_AUTO_START='0')
        source = self.root / '.omp/agent'
        source.mkdir(parents=True, exist_ok=True)
        config_path = source / 'config.yml'
        if not config_path.exists():
            config_path.write_text(OMP_CONFIG)
        self.app = CcbdApp(self.root)
        socket_path = self.app.paths.ccbd_tmux_socket_path
        assert socket_path.is_relative_to(self.root)
        self.sock = str(socket_path)
        self.base = ['tmux', '-f', '/dev/null', '-S', self.sock]
        assert list(self.app.project_namespace._backend_factory(socket_path=self.sock)._tmux_base()) == self.base
        coordinator = self.app.dispatcher._residency
        coordinator._summary_interval_s = .15
        self.workers = coordinator._workers
        for worker in self.workers.values():
            worker.idle_s, worker.probe_interval = self.idle, .2
        self.thread = threading.Thread(target=self.app.serve_forever, kwargs={'poll_interval': .04}, daemon=True)
        self.thread.start()
        self.client = CcbdClient(self.app.paths.ccbd_socket_path, timeout_s=30)

        def ready():
            try:
                return self.client.ping('ccbd')['diagnostics']['startup_stage'] == 'mounted'
            except (CcbdClientError, OSError, KeyError):
                return False

        self.wait('mounted', ready)
        if start:
            self.start_project()

    def start_project(self):
        from provider_core.pathing import session_filename_for_agent

        result = self.client.request('start', {'restore': True, 'auto_permission': False})
        assert set(result['started']) == set(self.names), result
        for name in self.names:
            runtime = self.app.registry.get(name)
            assert runtime.tmux_socket_path == self.sock, (runtime.tmux_socket_path, self.sock)
            self.panes[name] = pane = runtime.pane_id
            sidecar = self.app.paths.ccb_dir / session_filename_for_agent(self.provider, name)
            data = json.loads(sidecar.read_bytes())
            self.launches[name] = data['ccb_session_id']
            self.events[name] = Path(data[f'{self.provider}_completion_event_log'])
            pid = self.tmux('display-message', '-p', '-t', pane, '#{pane_pid}')
            assert pid, (name, pane, self.tmux('list-panes', '-a', '-F', '#{pane_id}|#{pane_dead}|#{@ccb_agent}'))
            self.owners[name] = int(pid)
        self.assert_private_server()

    def probe(self, n):
        if n != WORKER:
            return super().probe(n)
        try:
            return self.workers[n]._binding().native('interactive_probe')[0]
        except (OSError, RuntimeError):
            return {}

    def run(self):
        self.write_config()
        try:
            self.mount()
            self._scenarios()
        finally:
            self.unmount()
            self.cleanup()

    def _scenarios(self):
        from provider_backends.omp.interactive_residency import exited

        n = WORKER
        self.wait('ordinary native TUI ready', lambda: self.probe(n).get('ingress_ready'))
        marker = 'ordinary-context-' + uuid.uuid4().hex
        initial = self.loop.expect(n, marker, kind='direct')
        self.type(n, marker)
        self.press(n, 'Enter')
        self.wait('initial prompt reached the native model', lambda: initial.state == 'open')
        busy = self.manual('sleep', n)
        assert busy['last_result'] == 'blocked', busy
        initial.release.set()
        before = self.wait('ordinary history persisted',
                           lambda: p if (p := self.probe(n)).get('state') == 'idle' else None)
        self.type(n, 'unsent draft')
        self.wait('draft entered', lambda: self.native(n).get('draft_sha256') == digest('unsent draft'))
        refused = self.manual('sleep', n)
        assert refused['last_result'] == 'blocked' and refused['reason'] == 'editor_draft', refused
        assert self.native(n)['draft_sha256'] == digest('unsent draft')
        self.press(n, 'C-u')
        self.wait('editor empty again', lambda: self.probe(n).get('state') == 'idle')
        slept = self.manual('sleep', n)
        assert slept['state'] == 'hibernated' and slept['last_result'] == 'ok', slept
        record = self.checkpoint(n)
        assert record['checkpoint']['session_id'] == before['session_id']
        assert exited(record['ancestry'])
        assert self.tmux('display-message', '-t', self.panes[n], '-p', '#{pane_dead}') == '1'
        assert not self.app.dispatcher._residency.can_claim(n)
        assert visible_cells(self.capture_retained_screen(n)) == visible_cells(record['frame']['screen'])
        for _ in range(5):
            assert self.client.request('project_residency', {'action': 'status'})['status'] == 'ok'
            assert self.app.runtime_supervision.reconcile_once()[n] == 'hibernated'
        assert self.checkpoint(n) == record

        tokens = ['ordinary-wake-' + uuid.uuid4().hex for _ in range(2)]
        turns = [self.loop.expect(n, token) for token in tokens]
        offset = self.events[n].stat().st_size
        self.ask(tokens[0])
        wake = self.client.request('project_residency', {'action': 'wake', 'agent': n})
        assert wake['status'] == 'accepted', wake
        self.ask(tokens[1])
        for turn in turns:
            self.wait('queued request reached the original session', lambda: turn.state == 'open')
            assert marker in turn.primary.shape.raw
            turn.release.set()
        dispatcher = self.app.dispatcher

        def completed():
            jobs = {job.request.body: job for job in dispatcher._job_store.list_agent(n)}
            return all(token in jobs and jobs[token].status.value == 'completed' for token in tokens)

        self.wait('queued requests completed', completed)
        assert [item.turn.marker for item in self.loop.history(n, 'task')] == tokens
        after = self.wait('same native session ready', lambda: p if (p := self.probe(n)).get('state') == 'idle' else None)
        assert after['session_id'] == before['session_id'] and after['pid'] != before['pid']
        wake_instances = {event['runtime_instance_id'] for event in self.events_since(n, offset)
                          if event['type'] == 'extension_ready'}
        assert wake_instances == {after['runtime_instance_id']}, wake_instances
        assert self.checkpoint(n) is None
        assert self.tmux('display-message', '-t', self.panes[n], '-p', '#{@ccb_session_id}') == self.launches[n]

        self.set_idle(n, 1)
        self.wait('automatic idle sleep', lambda: self.state(n) == 'hibernated')
        record = self.checkpoint(n)
        sleeping_screen = self.capture_retained_screen(n)
        self.unmount()
        self.mount(start=False)
        self.wait('refreshed daemon retained sleep', lambda: self.state(n) == 'hibernated')
        assert self.checkpoint(n) == record
        assert self.capture_retained_screen(n) == sleeping_screen
        assert self.tmux('display-message', '-t', self.panes[n], '-p', '#{pane_dead}') == '1'

        from storage.atomic import atomic_write_json

        record_path = self.workers[n].path
        atomic_write_json(record_path, {**record, 'checkpoint': {**record['checkpoint'], 'fingerprint': 'wrong'}})
        refused = self.manual('wake', n)
        assert refused['last_result'] == 'blocked' and refused['reason'] == 'sleep_not_confirmed', refused
        assert self.tmux('display-message', '-t', self.panes[n], '-p', '#{pane_dead}') == '1'
        atomic_write_json(record_path, record)
        woke = self.manual('wake', n)
        assert woke['state'] == 'resident' and woke['last_result'] == 'ok', woke
        assert self.probe(n)['session_id'] == before['session_id']
        self.stage(json.dumps({'native_session_preserved': True, 'queued_once_fifo': len(tokens),
                               'captured_frame_retained': True, 'automatic_sleep': True,
                               'daemon_restart': True, 'bad_checkpoint_refused': True,
                               'ask_and_panel_shared_one_wake': True}))


    def capture_retained_screen(self, name):
        return subprocess.check_output(
            [*self.base, 'capture-pane', '-p', '-e', '-N', '-t', self.panes[name]],
            cwd=self.root, text=True, timeout=4,
        )


if __name__ == '__main__':
    isolated_run(Interactive)
