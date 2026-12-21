"""Opt-in Linux smoke. Run under unshare -Urnpf --mount-proc with only lo up, env -i, temporary HOME."""
import concurrent.futures
import http.server
import json
import os
import select
from pathlib import Path
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import uuid

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / 'lib'))


class Model(http.server.BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_POST(self):
        request = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        assert self.path in ('/beta/v1/chat/completions', '/alpha/v1/chat/completions')
        assert request['stream'] and request['model'] == 'fixture'
        # OMP may fork the same model for title generation. Count only
        # executions of the dispatched task, not metadata or caller turns.
        if self.path.startswith('/beta/') and 'CCB_REQ_ID:' in json.dumps(request['messages'][-1]):
            self.server.calls.append((time.monotonic(), request['messages']))
            if self.server.cancelling:
                if select.select([self.connection], [], [], 10)[0]:
                    try:
                        assert not self.connection.recv(1)
                    except ConnectionResetError:
                        pass  # An aborted HTTP stream may send RST rather than FIN.
                    self.server.disconnected.set()
                return
            assert self.server.release.wait(12)
        elif self.path.startswith('/alpha/'):
            self.server.caller_calls.append(time.monotonic())
        else:
            self.server.metadata.append((len(request['messages']), request['messages'][-1]['role']))
        self.send_response(200)
        self.send_header('Content-Type', 'text/event-stream')
        self.end_headers()
        for delta, finish in [({'role': 'assistant'}, None), ({'content': 'local confirmation'}, None), ({}, 'stop')]:
            data = dict(id='local', object='chat.completion.chunk', created=int(time.time()), model='fixture',
                        choices=[dict(index=0, delta=delta, finish_reason=finish)])
            self.wfile.write(('data: ' + json.dumps(data) + '\n\n').encode())
        self.wfile.write(b'data: [DONE]\n\n')


def memory(pid):
    lines = Path(f'/proc/{pid}/smaps_rollup').read_text().splitlines()
    return tuple(int(next(line for line in lines if line.startswith(key)).split()[1]) for key in ('Pss:', 'SwapPss:'))


def descendants(pid):
    return {child for path in Path(f'/proc/{pid}/task').glob('*/children') for child in path.read_text().split()}


def tree(pid):
    children = descendants(pid)
    return tuple(map(sum, zip(memory(pid), *(tree(child) for child in children))))


class Smoke:
    names = ('alpha', 'beta')

    def __init__(self, root, server):
        self.root, self.server = root, server
        self.sock = str(root / 'test.sock')
        self.panes = {}
        self.thread = None
        self.acks = []
        self.wakes = []
        self.mem = []
        self.sessions = {}
        self.calls = []
        self.seen = set()
        self.owners = {}
        self.start = time.monotonic()

    def tmux(self, *args):
        return subprocess.check_output(['tmux', '-S', self.sock, *args], cwd=self.root, text=True, timeout=4).strip()

    def stage(self, label):
        print(round(time.monotonic() - self.start, 2), label, flush=True)

    def wait(self, label, test, timeout=18):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            value = test()
            if value:
                self.stage(label)
                return value
            time.sleep(.04)
        for n in self.names:
            d = self.app.dispatcher
            detail = d._residency.observation_for(n)
            rt = self.app.registry.get(n)
            job = d.latest_for_agent(n)
            print(n, rt.state, rt.health, rt.pane_state, rt.desired_state, 'queue', rt.queue_depth,
                  *(detail.get(k) for k in ('reason', 'detail', 'residency_state', 'residency_reason')),
                  'job', job.status if job else None, 'ready', d._residency.can_claim(n), flush=True)
            print('events', [json.loads(row).get('type') for row in self.events[n].read_text().splitlines()[-6:]],
                  'children', len(descendants(self.owners[n])), 'executor', d._residency._executor.stats(), flush=True)
        raise TimeoutError(label)

    def launch(self, n):
        from provider_backends.omp.launcher import build_runtime_launcher
        from provider_core.pathing import session_filename_for_agent
        app, root = self.app, self.root
        paths = app.paths
        context = SimpleNamespace(paths=paths, project=SimpleNamespace(project_root=root, project_id=app.project_id))
        spec = app.registry.spec_for(n)
        plan = SimpleNamespace(workspace_path=root)
        runtime = paths.agent_provider_runtime_dir(n, 'omp')
        launch = uuid.uuid4().hex
        launcher = build_runtime_launcher()
        prepared = launcher.prepare_launch_context(context, spec, plan, runtime, {})
        agent = Path(prepared['omp_home']) / '.omp/agent'
        agent.mkdir(parents=True, exist_ok=True)
        (agent / 'config.yml').write_text('startup:\n  setupWizard: false\n  checkUpdate: false\n')
        cmd = launcher.build_start_cmd(SimpleNamespace(restore=False), spec, runtime, launch, prepared)
        assert 'worker.py' in cmd and 'collab_runtime' not in cmd
        self.events[n] = Path(prepared['omp_completion_event_log'])
        pane = self.tmux('new-session', '-d', '-P', '-F', '#{pane_id}', '-s', n, '-c', str(root), cmd)
        self.panes[n] = pane
        for key, val in dict(agent=n, project_id=app.project_id, session_id=launch, managed_by='ccbd', slot=n).items():
            self.tmux('set-option', '-p', '-t', pane, '@ccb_' + key, val)
        owner = int(self.tmux('display-message', '-p', '-t', pane, '#{pane_pid}'))
        self.owners[n] = owner
        payload = launcher.build_session_payload(context, spec, plan, runtime, root, pane, n, cmd, launch, prepared)
        payload.update(active=True, tmux_socket_path=self.sock, ccb_managed_by='ccbd', ccb_slot=n)
        session = paths.ccb_dir / session_filename_for_agent('omp', n)
        session.write_text(json.dumps(payload))
        rt = app.runtime_service.attach(agent_name=n, provider='omp', workspace_path=str(root), fresh_launch=True,
            runtime_ref='tmux:' + pane, session_ref=str(session), session_file=str(session),
            session_id=payload.get('omp_session_id'), runtime_root=str(runtime), managed_by='ccbd',
            backend_type=spec.runtime_mode.value, terminal_backend='tmux', pane_id=pane, active_pane_id=pane,
            tmux_socket_path=self.sock, pane_state='alive', health='healthy', binding_source='provider-session')
        app.runtime_service.patch_runtime_state(rt, desired_state='mounted')

    def mount(self):
        from ccbd.app import CcbdApp
        from ccbd.socket_client import CcbdClient, CcbdClientError
        self.app = CcbdApp(self.root)
        if not self.panes:
            self.events = {}
            for n in self.names:
                self.launch(n)
        coord = self.app.dispatcher._residency
        coord._summary_interval_s = .15
        self.workers = coord._workers
        assert set(self.workers) == set(self.names)
        for w in self.workers.values():
            w.idle_s, w.min_resident_s, w.probe_interval, w.not_before = .65, .5, .2, 0
        self.thread = threading.Thread(target=self.app.serve_forever, kwargs={'poll_interval': .04}, daemon=True)
        self.thread.start()
        client = CcbdClient(self.app.paths.ccbd_socket_path)
        self.client = client
        def ready():
            try:
                return client.ping('ccbd')['diagnostics']['startup_stage'] == 'mounted'
            except (CcbdClientError, OSError, KeyError):
                return False
        self.wait('mounted', ready)

    def unmount(self):
        if self.thread:
            self.app.request_shutdown()
            self.thread.join(5)
            assert not self.thread.is_alive()
            self.thread = None

    def ask(self, token):
        started = time.monotonic()
        result = subprocess.run([sys.executable, str(REPO / 'bin/ask.py'), 'beta', '--', token],
            cwd=self.root, env=dict(os.environ, CCB_CALLER_ACTOR='alpha'), timeout=12, capture_output=True, text=True)
        if result.returncode:
            raise RuntimeError(f'isolated CLI failed: {result.returncode}')
        self.acks.append(time.monotonic() - started)
        return started

    def sleep_proof(self):
        def asleep():
            return all(w.summary['residency_state'] == 'hibernated' for w in self.workers.values())
        self.wait('both hibernated', asleep)
        for n, w in self.workers.items():
            saved = json.loads(w.path.read_text())
            cp = saved['checkpoint']
            assert self.sessions.setdefault(n, cp['session_id']) == cp['session_id']
            assert saved['previous'] not in self.seen
            self.seen.add(saved['previous'])
            assert int(self.tmux('display-message', '-p', '-t', self.panes[n], '#{pane_pid}')) == self.owners[n]
            assert 'hibernated' in json.dumps(self.client.queue(n, detail=True))
            for _ in range(10):
                assert self.app.dispatcher._residency.observation_for(n)['residency_state'] == 'hibernated'
            assert not descendants(self.owners[n])
        return tree(self.owners['beta'])

    def round(self, count):
        before = len(self.server.calls)
        markers = [uuid.uuid4().hex for _ in range(count)]
        self.server.release.clear()
        with concurrent.futures.ThreadPoolExecutor(count) as pool:
            starts = list(pool.map(self.ask, markers))
        self.wait('native request', lambda: len(self.server.calls) > before)
        self.wakes.append(self.server.calls[before][0] - min(starts))
        live = tree(self.owners['beta'])
        from provider_backends.omp.worker import process
        child, = descendants(self.owners['beta'])
        born = process(int(child))[1]
        time.sleep(.85)
        assert self.workers['beta'].summary['residency_state'] != 'hibernated'
        assert len(self.server.calls) == before + 1
        self.server.release.set()
        sleeping = self.sleep_proof()
        assert not Path(f'/proc/{child}').exists() or process(int(child))[1] != born
        self.mem.append((live, sleeping))
        d = self.app.dispatcher
        jobs = [j for j in d._job_store.list_agent('beta') if j.request.body in markers]
        unique = {j.job_id: d.get(j.job_id) for j in jobs}
        assert len(unique) == count and all(j.status.value == 'completed' for j in unique.values())
        order = [j.request.body for j in unique.values()]
        actual = [messages for _, messages in self.server.calls[before:]]
        assert len(actual) == count, (len(actual), count, self.server.metadata)
        for messages, token in zip(actual, order):
            assert token in json.dumps(messages[-1]) and all(t in json.dumps(messages) for t in self.calls)
            self.calls.append(token)
        replies = {j.job_id: d.get(j.job_id) for j in d._job_store.list_agent('alpha')}
        assert len(replies) == len(self.calls) and all(j.status.value == 'completed' for j in replies.values())
        cp = json.loads(self.workers['alpha'].path.read_text())['checkpoint']
        entries = [json.loads(line) for line in Path(cp['session_path']).read_text().splitlines()]
        received = [e for e in entries if e.get('customType') == 'ccb-reply']
        assert len(received) == len(self.calls) == len({e['details']['delivery_id'] for e in received})
        assert all('local confirmation' in e['content'] for e in received)

    def _replacement(self):
        # Run an entire demand cycle in a separate OS process, retaining
        # only the original tmux server, durable records and local provider.
        before = len(self.server.calls)
        self.server.release.set()
        token = uuid.uuid4().hex
        checkpoint = self.workers['beta'].path
        generation = json.loads(checkpoint.read_text())['binding']['daemon']
        args = json.dumps(dict(owners=self.owners, panes=self.panes,
                               events={n: str(p) for n,p in self.events.items()}, token=token))
        result = subprocess.run([sys.executable, '-c', '''
import json, os, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from omp_worker_smoke import Smoke
assert os.getppid() == 1
state = json.loads(sys.argv[2])
s = Smoke(Path.cwd(), None)
s.owners, s.panes = state['owners'], state['panes']
s.events = {n: Path(p) for n, p in state['events'].items()}
try:
    s.mount()
    s.ask(state['token'])
    d = s.app.dispatcher
    def completed():
        job = d.latest_for_agent('beta')
        return job and job.request.body == state['token'] and job.status.value == 'completed'
    s.wait('replacement completed', completed)
    s.sleep_proof()
finally:
    s.unmount()
''', str(REPO / 'test'), args], cwd=self.root, timeout=45)
        assert result.returncode == 0 and len(self.server.calls) == before + 1
        assert token in json.dumps(self.server.calls[-1][1][-1])
        assert all(t in json.dumps(self.server.calls[-1][1]) for t in self.calls)
        self.calls.append(token)
        for n, w in self.workers.items():
            saved = json.loads(w.path.read_text())
            assert saved['binding']['daemon'] > generation
            assert saved['checkpoint']['session_id'] == self.sessions[n]
            assert saved['previous'] not in self.seen
            self.seen.add(saved['previous'])

    def _cancel(self):
        self.server.cancelling = True
        before = len(self.server.calls)
        event_offset = self.events['beta'].stat().st_size
        caller = self.workers['alpha'].path.read_bytes()
        token = uuid.uuid4().hex
        self.ask(token)
        self.wait('cancellable request', lambda: len(self.server.calls) > before)
        d = self.app.dispatcher
        job = d.latest_for_agent('beta')
        assert job.request.body == token and job.status.value == 'running'
        self.client.cancel(job.job_id)
        assert d.get(job.job_id).status.value == 'cancelled'
        self.wait('native stream cancelled', self.server.disconnected.is_set, timeout=6)
        assert len(self.server.calls) == before + 1
        self.server.cancelling = False
        w = self.workers['beta']
        self.wait('cancelled worker asleep', lambda: w.summary['residency_state'] == 'hibernated')
        saved = json.loads(w.path.read_text())
        assert saved['checkpoint']['session_id'] == self.sessions['beta'] and saved['previous'] not in self.seen
        self.seen.add(saved['previous'])
        assert not descendants(self.owners['beta']) and self.workers['alpha'].path.read_bytes() == caller
        with self.events['beta'].open('rb') as stream:
            stream.seek(event_offset)
            assert sum(json.loads(row)['type'] == 'agent_end' for row in stream) == 1
        self.round(1)
        assert len(self.server.calls) == before + 2 and d.get(job.job_id).status.value == 'cancelled'
        self.stage('post-cancel ask and receipt verified')

    def _wrong_session(self):
        # Only the disposable test checkpoint is changed. A mismatch must
        # neither launch a blank worker nor claim the queued request.
        w = self.workers['beta']
        saved = json.loads(w.path.read_text())
        saved['checkpoint']['session_id'] = self.sessions['alpha']
        assert self.sessions['alpha'] != self.sessions['beta']
        w.path.write_text(json.dumps(saved))
        before = len(self.server.calls)
        token = uuid.uuid4().hex
        self.ask(token)
        self.wait('wrong session blocked', lambda: w.summary['residency_state'] == 'wake_blocked')
        d = self.app.dispatcher
        job = d.latest_for_agent('beta')
        assert job.request.body == token
        from ccbd.services.dispatcher_runtime.residency_runtime.demand import scan_demand
        scan = scan_demand(d, 'beta')
        assert job.status.value == 'accepted' and not scan.active_job_id
        assert scan.head.job_id == job.job_id and scan.head.status == 'queued'
        assert all(j.status.value == 'accepted' for j in d._job_store.list_agent('beta') if j.job_id == job.job_id)
        self.stage('unclaimed queue head')
        assert not descendants(self.owners['beta']) and len(self.server.calls) == before
        self.client.cancel(job.job_id)
        assert d.get(job.job_id).status.value == 'cancelled'

    def run(self):
        os.environ.update(CCB_TMUX_SOCKET_PATH=self.sock, CCB_CCBD_IDLE_FULL_HEARTBEAT_INTERVAL_S='0.1',
                          CCB_TEST_ROOTS=str(self.root), CCB_SOURCE_ALLOWED_ROOTS=str(self.root))
        extension = self.root / 'local.ts'
        extension.write_text('''export default function(pi: any) {
          pi.registerProvider("loopback", {baseUrl: "http://127.0.0.1:PORT/" + process.env.CCB_CALLER_ACTOR + "/v1", apiKey: "local", api: "openai-completions",
            models: [{ id: "fixture", name: "Fixture", reasoning:false, input:["text"],
            cost: { input:0, output:0, cacheRead:0, cacheWrite:0 }, contextWindow:32768, maxTokens:512 }] });
        }'''.replace('PORT', str(self.server.server_port)))
        (self.root / '.ccb').mkdir()
        (self.root / '.ccb/ccb.config').write_text('cmd; alpha:omp,beta:omp\n' + ''.join(
            f'\n[agents.{n}]\nenv = {{ CCB_OMP_WORKER = "1" }}\nstartup_args = ["--extension", "{extension}", "--model", "loopback/fixture"]\n'
            for n in self.names))
        from project_command_trust import approve_project_commands
        approve_project_commands(self.root)
        self.server.caller_calls = []
        self.server.metadata = []
        self.server.cancelling = False
        self.server.disconnected = threading.Event()
        try:
            self.mount()
            self.round(1)
            self.round(1)
            self.unmount()
            self._replacement()
            self.mount()
            self.round(2)
            self.round(1)
            print('tasks', len(self.calls), 'instances', len(self.seen), 'parent CLI ms', [round(x*1000) for x in self.acks],
                  'first model ms', [round(x*1000) for x in self.wakes], 'PSS/SwapPss KiB', self.mem,
                  'median reduction', round(statistics.median(1-b[0]/a[0] for a,b in self.mem)*100, 2))
            self.stage(f'caller model requests: {len(self.server.caller_calls)}')
            self._cancel()
            self._wrong_session()
        finally:
            self.server.release.set()
            try:
                self.unmount()
            finally:
                if self.panes:
                    subprocess.run(['tmux', '-S', self.sock, 'kill-server'], capture_output=True, timeout=3)


if __name__ == '__main__':
    # /sys/class/net may still show the host interfaces; /proc/net/dev belongs to the namespace.
    interfaces = [line.split(':')[0].strip() for line in Path('/proc/net/dev').read_text().splitlines()[2:]]
    if os.getpid() != 1 or any(name != 'lo' for name in interfaces):
        raise SystemExit('requires isolated PID and network namespaces')
    with tempfile.TemporaryDirectory(prefix='w-') as tmp, http.server.ThreadingHTTPServer(('127.0.0.1', 0), Model) as server:
        root = Path(tmp)
        path = os.environ['PATH']
        os.environ.clear()
        os.environ.update(PATH=path, HOME=str(root), LANG='C.UTF-8', TERM='xterm-256color', TMPDIR=str(root),
                          TMUX_TMPDIR=str(root), XDG_RUNTIME_DIR=str(root), PYTHONDONTWRITEBYTECODE='1', NO_UPDATE_NOTIFIER='1')
        os.chdir(root)
        server.release, server.calls = threading.Event(), []
        threading.Thread(target=server.serve_forever, daemon=True).start()
        Smoke(root, server).run()
