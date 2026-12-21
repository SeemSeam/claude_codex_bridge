"""Opt-in Linux multi-provider residency smoke.

Run inside an isolated PID and network namespace, exactly like test/omp_worker_smoke.py::

    unshare -Urnpf --mount-proc env -i PATH="$PATH" .venv/bin/python test/residency_smoke.py
    ... test/residency_smoke.py --alpha pi --beta omp              # reverse direction
    ... test/residency_smoke.py --alpha codex --beta pi --quick    # another pair, fewest rounds

The smoke brings ``lo`` up inside the namespace itself; a fresh one starts with it down.

The caller ``alpha`` asks ``beta`` through the real ask CLI and CCBD socket.
Every actor is started by the registered provider launcher through the
residency wrapper (``provider_backends.residency.launcher``), attached by the
runtime service and driven by the dispatcher's residency coordinator. Nothing
here addresses a supervisor socket or delivers a native request: model answers
come from test/residency_loopback.py and a provider without a worker driver on
this host is refused with its code.

Proven per direction: an ondemand worker has no child until its first task,
both workers hibernate once idle and their native pids are gone, a long silence
neither wakes nor replays, a later task resumes the original session with every
earlier token still in the model context, concurrent asks run one at a time in
FIFO order, the caller receives one receipt per task, a separate CCBD process
adopts the sleeping workers, and a cancelled or wrongly checkpointed task never
reaches the model.
"""
from __future__ import annotations

import argparse
import concurrent.futures
from dataclasses import replace
import json
import os
from pathlib import Path
import re
import shutil
import statistics
import subprocess
import sys
import tempfile
import threading
import time
import uuid

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / 'lib'))
sys.path.insert(0, str(REPO / 'test'))

from residency_loopback import Loopback  # noqa: E402

OMP = 'omp'
PI = 'pi'
BUILTIN = (OMP, PI)  # providers whose loopback fixture lives in this file
MODES = ('auto', 'ondemand', 'always')
RESTING = ('hibernated', 'cold')
OMP_CONFIG = 'startup:\n  setupWizard: false\n  checkUpdate: false\n'
OMP_EXTENSION = '''export default function(pi: any) {
  pi.registerProvider("loopback", {baseUrl: "http://127.0.0.1:PORT/" + process.env.CCB_CALLER_ACTOR + "/v1", apiKey: "local", api: "openai-completions",
    models: [{ id: "fixture", name: "Fixture", reasoning:false, input:["text"],
    cost: { input:0, output:0, cacheRead:0, cacheWrite:0 }, contextWindow:32768, maxTokens:512 }] });
}'''
_SECRET = re.compile(r'[0-9A-Za-z_\-]{24,}')


def redact(text, root='') -> str:
    """Codes and counts only: signatures, session ids, tokens and paths become placeholders."""
    text = str(text).replace(str(root), '<root>') if root else str(text)
    return _SECRET.sub('<id>', text)[:160]


def memory(pid):
    lines = Path(f'/proc/{pid}/smaps_rollup').read_text().splitlines()
    return tuple(int(next(line for line in lines if line.startswith(key)).split()[1]) for key in ('Pss:', 'SwapPss:'))


def descendants(pid):
    return {child for path in Path(f'/proc/{pid}/task').glob('*/children') for child in path.read_text().split()}


def tree(pid):
    children = descendants(pid)
    return tuple(map(sum, zip(memory(pid), *(tree(child) for child in children))))


def born(pid):
    from provider_backends.residency import transport
    return transport.process(pid)[1]


def exited(pid, start):
    try:
        return born(pid) != start  # the kernel start time separates a reused pid from the old process
    except ProcessLookupError:
        return True


def natives(pid):
    """Kernel start time of every live descendant: what a later sample proves has exited."""
    found = {}
    for child in descendants(pid):
        try:
            found[child] = born(child)
        except ProcessLookupError:
            pass  # it exited between the two reads
    return found


def settings_of(text, default):
    """``NAME=PROVIDER[:MODE]``, for OMP and every supervised provider alike."""
    name, _, rest = text.partition('=')
    provider, _, mode = rest.partition(':')
    mode = mode or default
    assert name.isalnum() and provider and mode in MODES, f'bad actor {text!r}'
    return name, provider, mode


def title_request(exchange):
    """A provider naming the session (OpenCode: system, then a user turn "Generate a title for this conversation: ...",
    then a user turn quoting the task): the instruction is a user turn of its own and no tools are offered."""
    return exchange.title_in == ('user',) and not exchange.tools


def models():
    """Models' protocol handlers and fixtures; None when that module is absent."""
    try:
        import residency_models
    except ImportError:
        return None
    return residency_models


def write(path, content):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content if isinstance(content, bytes) else content.encode())


class Residency:
    """One isolated CCBD project, its actors and the daemon that owns them."""
    def __init__(self, root, loop, actors, *, idle=.65, silence=2., rounds=3, deadline=None, legacy_omp=False, cancel=True):
        self.root, self.loop, self.actors, self.legacy_omp, self.cancel_scenario = root, loop, actors, legacy_omp, cancel
        self.names = [name for name, _, _ in actors]
        self.worker_names = [name for name, _, mode in actors if mode != 'always']
        self.caller, self.target = self.names[:2]
        self.sock = str(root / 'test.sock')
        self.idle, self.silence, self.rounds = idle, silence, max(1, rounds)
        self.deadline = time.monotonic() + deadline if deadline else None
        self.panes, self.owners, self.native = {}, {}, {}
        self.thread = self.app = None
        self.acks, self.wakes, self.restarts, self.mem, self.mounts = [], [], [], [], []
        self.sessions, self.calls, self.seen = {}, [], set()
        self.start = time.monotonic()

    # -- observation ----------------------------------------------------------

    def tmux(self, *args):
        return subprocess.check_output(['tmux', '-S', self.sock, *args], cwd=self.root, text=True, timeout=4).strip()

    def stage(self, label):
        print(round(time.monotonic() - self.start, 2), label, flush=True)

    def wait(self, label, test, timeout=30):
        end = time.monotonic() + timeout
        if self.deadline:
            end = min(end, self.deadline)
        while time.monotonic() < end:
            value = test()
            if value:
                self.stage(label)
                return value
            time.sleep(.04)
        self.diagnose(label)
        raise TimeoutError(label)

    def job_codes(self, jobs):
        """Status and reason codes of jobs with their counts, and the diagnostic key names of failed ones. Never text."""
        codes, keys = {}, set()
        for job in jobs:
            decision = job.terminal_decision if isinstance(job.terminal_decision, dict) else {}
            code = (job.status.value, redact(decision.get('reason'), self.root))
            codes[code] = codes.get(code, 0) + 1
            if job.status.value in ('failed', 'incomplete'):
                keys.update(key for key in (decision.get('diagnostics') or {}) if isinstance(key, str))
        return dict(codes=sorted(codes.items())[:8], failed_diagnostic_keys=sorted(keys)[:8])

    def shapes(self, label, calls):
        """The structure behind a failed check: roles, flags and counts of at most four requests, never their text."""
        for call in calls[:4]:
            print(label, call.actor, call.kind, call.protocol, call.shape, flush=True)

    def diagnose(self, label):
        """Why a wait ended: residency and job states, reason codes and counts. Never content."""
        print('TIMEOUT', label, 'model', self.loop.counts() if self.loop else {}, flush=True)
        if self.app is None:
            return
        d = self.app.dispatcher
        for n in self.names:
            worker = d._residency._workers.get(n)
            rt, obs = d._registry.get(n), d._residency.observation_for(n)
            jobs = d._job_store.list_agent(n)
            data = self.session(n)
            print(n, 'residency', (worker.summary['residency_state'], worker.summary.get('residency_reason')) if worker else None,
                  'runtime', None if rt is None else (rt.state, rt.health, rt.pane_state, rt.desired_state, rt.queue_depth),
                  'observation', obs.get('reason'), redact(obs.get('detail'), self.root), 'jobs', len(jobs),
                  self.job_codes(jobs),
                  'children', len(descendants(self.owners[n])) if n in self.owners else None,
                  'identity mismatch', self.identity_mismatch(n, data), 'control', self.control(n, data), flush=True)
            if self.loop is not None:
                self.shapes('recent', self.loop.history(n)[-3:])
        print('executor', d._residency._executor.stats(), flush=True)

    IDENTITY = ('agent_name', 'provider', 'ccb_project_id', 'pane_id', 'tmux_socket_path', 'workspace_path',
                'runtime_dir', 'active', 'ccb_worker_signature', 'ccb_worker_mode', 'start_dir', 'work_dir')

    def session(self, n):
        """The actor's session record as the real launch wrote it; empty when it cannot be read."""
        from provider_core.pathing import session_filename_for_agent
        try:
            path = self.app.paths.ccb_dir / session_filename_for_agent(self.app.registry.spec_for(n).provider, n)
            return json.loads(path.read_text())
        except (OSError, ValueError, AttributeError):
            return {}

    def identity_mismatch(self, n, data):
        """Names of the session identity fields a daemon binding would refuse for ``n``. Bounded, never values."""
        from provider_backends.residency import policy
        if not data:
            return ('session_unreadable',)
        app = self.app
        rt, spec = app.registry.get(n), app.registry.spec_for(n)
        if rt is None:
            return ()
        supervised = spec.provider != OMP
        expected = dict(agent_name=n, provider=spec.provider, ccb_project_id=rt.project_id, pane_id=rt.pane_id,
                        tmux_socket_path=rt.tmux_socket_path, workspace_path=rt.workspace_path, active=True,
                        runtime_dir=str(app.paths.agent_provider_runtime_dir(n, spec.provider)),
                        ccb_worker_signature=policy.signature(spec) if supervised else None,
                        ccb_worker_mode=policy.mode(spec) if supervised else None)
        view = dict(data)
        try:
            for key in ('start_dir', 'work_dir'):
                view[key] = Path(str(view.get(key) or '')).resolve() if view.get(key) else None
            expected.update(start_dir=app.paths.ccb_dir.parent.resolve(), work_dir=Path(rt.workspace_path).resolve())
        except OSError:
            expected.pop('start_dir', None)
            expected.pop('work_dir', None)
        # Some provider launchers omit `provider`; like the daemon's binding, it must match only when present.
        return tuple(key for key in self.IDENTITY if key in expected and view.get(key) != expected[key]
                     and not (key == 'provider' and key not in view))

    def lease(self):
        try:
            return json.loads(self.app.paths.ccbd_lease_path.read_text())
        except (OSError, ValueError):
            return {}

    def status(self, n):
        """The supervisor's own status, asked as the daemon asks it from inside the daemon process; codes only."""
        from ccbd.services.dispatcher_runtime.residency_runtime import workers
        from provider_backends.residency import policy, transport
        d = self.app.dispatcher
        rt, spec, data, lease = d._registry.get(n), d._registry.spec_for(n), self.session(n), self.lease()
        try:
            if spec.provider == OMP:  # the M5 worker answers through the daemon's own binding
                answer = workers.Binding(d, n).call('status')
            else:  # the identity the daemon's binding derives, read from the real records: read-only, so also while busy
                request = dict(operation='status', signature=policy.signature(spec), actor=n, launch=data.get('ccb_session_id'),
                               cwd=str(Path(data['work_dir']).resolve()), generation=lease.get('generation'),
                               project_id=rt.project_id)
                answer = transport.call(data['ccb_worker_socket'], request, 5)
        except Exception as exc:
            return dict(refused=redact(exc, self.root))
        probe = answer.get('probe') or {}
        return dict(phase=answer.get('phase'), detail=redact(answer.get('detail'), self.root),
                    probe_reason=redact(probe.get('reason'), self.root), child=answer.get('child') is not None)

    def control(self, n, data):
        """Control-channel facts of a failed wait: booleans, counts and reason codes only."""
        rt, worker, owner = self.app.registry.get(n), getattr(self, 'workers', {}).get(n), self.owners.get(n)
        lease = self.lease()
        socket = Path(str(data.get('ccb_worker_socket'))) if data.get('ccb_worker_socket') else None
        alive = bool(owner) and Path(f'/proc/{owner}').exists()
        try:
            children = len(descendants(owner)) if alive else None
        except OSError:
            children = None
        probe = getattr(worker, 'probe', None) or {}
        return dict(pane_alive=alive, children=children, control_socket=bool(socket and socket.exists()),
                    lease_mounted=lease.get('mount_state') == 'mounted',
                    lease_generation=bool(rt is not None and rt.daemon_generation == lease.get('generation')),
                    probe_reason=redact(probe.get('reason'), self.root) if probe else None,
                    ready=bool(getattr(worker, 'ready', None)), opening=bool(getattr(worker, 'opening_since', None)),
                    supervisor=self.status(n))

    def children(self, n):
        return descendants(self.owners[n])

    def resting(self, n):
        worker = self.workers[n]
        return worker.summary['residency_state'] in RESTING and not self.children(n)

    def residency_states(self, n):
        """The residency states the queue API reports for ``n``."""
        found = []

        def visit(value):
            if isinstance(value, dict):
                for key, item in value.items():
                    if key == 'residency_state':
                        found.append(item)
                    else:
                        visit(item)
            elif isinstance(value, list):
                for item in value:
                    visit(item)

        visit(self.client.queue(n, detail=True))
        return set(found)

    # -- project configuration and fixtures -------------------------------------

    def write_config(self):
        lines = ['cmd; ' + ','.join(f'{name}:{provider}' for name, provider, _ in self.actors)]
        for name, provider, mode in self.actors:
            env, args = self.settings(name, provider, mode)
            lines += ['', f'[agents.{name}]']
            if env:
                lines.append('env = { ' + ', '.join(f'{key} = "{value}"' for key, value in env.items()) + ' }')
            if args:
                lines.append('startup_args = [' + ', '.join(json.dumps(arg) for arg in args) + ']')
        (self.root / '.ccb').mkdir(exist_ok=True)
        (self.root / '.ccb/ccb.config').write_text('\n'.join(lines) + '\n')
        if any(provider == OMP for _, provider, _ in self.actors):
            (self.root / 'local.ts').write_text(OMP_EXTENSION.replace('PORT', str(self.loop.server_port)))

    def settings(self, name, provider, mode):
        """Agent ``env`` and ``startup_args``: what the real launcher exports for this provider."""
        args = ()
        if provider == OMP:
            args = ('--extension', str(self.root / 'local.ts'), '--model', 'loopback/fixture')
            if mode == 'always':
                return {}, args
            if mode == 'auto' and self.legacy_omp:
                return {'CCB_OMP_WORKER': '1'}, args  # the M5 contract, as test/omp_worker_smoke.py selects it
        elif provider == PI:
            args = ('--provider', 'loopback', '--model', 'fixture')
        else:
            from provider_backends.residency import policy
            module = models()
            assert module is not None and policy.supported(provider), f'no loopback fixture for {provider}: {policy.blocker(provider)}'
            self.loop.install(module)
            fixture = module.config(provider, name, self.loop.url(name))
            args, protocol = tuple(fixture['startup_args']), fixture['protocol']
            self.loop.declare(name, protocol)
            self.loop.rule(name, title_request)
            return dict(fixture['env'], CCB_RESIDENCY=mode), args
        return dict({'PI_OFFLINE': '1'} if provider == PI else {}, CCB_RESIDENCY=mode), args  # OMP ondemand is a cold worker

    def fixture(self, provider, name, home):
        """Files of a built-in provider, below the home the real launcher prepared."""
        if provider == OMP:
            return {'.omp/agent/config.yml': OMP_CONFIG}
        model = dict(id='fixture', name='Fixture', reasoning=False, input=['text'], cost=dict(input=0, output=0, cacheRead=0, cacheWrite=0), contextWindow=32768, maxTokens=512)
        loopback = dict(baseUrl=self.loop.url(name) + '/v1', apiKey='local', api='openai-completions', models=[model])
        return {'models.json': json.dumps(dict(providers=dict(loopback=loopback)))}

    def plan(self, n, spec):
        """The project workspace every actor of this smoke runs in."""
        from workspace.models import WorkspacePlan
        return WorkspacePlan(project_id=self.app.project_id, project_root=self.root, project_slug=self.app.paths.project_slug,
                             agent_name=n, workspace_mode=spec.workspace_mode, workspace_path=self.root, binding_path=None,
                             source_root=self.root, branch_name=None, branch_template=None, unsafe_shared_workspace=False)

    def launcher(self, spec, context, plan):
        """The registered launcher, decorated only to place the private fixture around its real command."""
        from cli.services.runtime_launch_runtime import runtime_launcher
        real, module = runtime_launcher(spec.provider), None if spec.provider in BUILTIN else models()
        url = self.loop.url(spec.name)

        def build_start_cmd(command, spec, runtime_dir, launch_session_id, *, prepared_state=None):
            if module is None:  # OMP and Pi read their fixture from the home the launcher prepares.
                prepared = real.prepare_launch_context(context, spec, plan, runtime_dir, dict(prepared_state or {}))
                home = Path(prepared[f'{spec.provider}_home'])
                for relative, content in self.fixture(spec.provider, spec.name, home).items():
                    write(home / relative, content)
            start_cmd = real.build_start_cmd(command, spec, runtime_dir, launch_session_id, prepared_state=prepared_state)
            if module is not None:  # the real command names the homes its environment exports
                for path, content in module.plant(spec.provider, spec.name, url, start_cmd).items():
                    write(path, content)
            return start_cmd

        return replace(real, build_start_cmd=build_start_cmd)

    # -- lifecycle ---------------------------------------------------------------

    def launch(self, n):
        """Start one actor through the real launch path, then attach it as a mounted runtime."""
        from ccbd.start_flow_runtime.service_context import build_start_context
        from cli.services.runtime_launch_runtime import (
            best_effort_kill_tmux_pane, create_detached_tmux_pane, launch_runtime, launch_session_id,
            pane_meets_minimum_size, pane_title_marker, write_session_file,
        )
        from provider_core.pathing import session_filename_for_agent
        from terminal_runtime import TmuxBackend
        from cli.services.runtime_launch_runtime.tmux_backend import create_tmux_backend
        from terminal_runtime.placeholders import pane_placeholder_cmd
        app, root = self.app, self.root
        spec = app.registry.spec_for(n)
        command, context = build_start_context(project_root=root, project_id=app.project_id, paths=app.paths,
                                               requested_agents=(n,), restore=False, auto_permission=False)
        plan = self.plan(n, spec)
        # As in a background mount, the actor is bound to a preallocated pane of its project's tmux server.
        pane = create_detached_tmux_pane(create_tmux_backend(TmuxBackend, self.sock), cmd=pane_placeholder_cmd(),
                                         cwd=root, session_name=f'ccb-{n}')
        launch_runtime(context, command, spec, plan, self.launcher(spec, context, plan), backend_factory=TmuxBackend,
                       pane_title_marker_fn=pane_title_marker, launch_session_id_fn=launch_session_id,
                       create_detached_tmux_pane_fn=create_detached_tmux_pane, pane_meets_minimum_size_fn=pane_meets_minimum_size,
                       best_effort_kill_tmux_pane_fn=best_effort_kill_tmux_pane, write_session_file_fn=write_session_file,
                       assigned_pane_id=pane, style_index=self.names.index(n), tmux_socket_path=self.sock,
                       allow_detached_fallback=False)
        session = app.paths.ccb_dir / session_filename_for_agent(spec.provider, n)
        data = json.loads(session.read_text())
        pane = data['pane_id']
        self.panes[n], self.owners[n] = pane, int(self.tmux('display-message', '-p', '-t', pane, '#{pane_pid}'))
        rt = app.runtime_service.attach(
            agent_name=n, provider=spec.provider, workspace_path=str(root), fresh_launch=True,
            runtime_ref='tmux:' + pane, session_ref=str(session), session_file=str(session),
            session_id=data.get(f'{spec.provider}_session_id'),
            runtime_root=str(app.paths.agent_provider_runtime_dir(n, spec.provider)), managed_by='ccbd',
            backend_type=spec.runtime_mode.value, terminal_backend='tmux', pane_id=pane, active_pane_id=pane,
            tmux_socket_path=self.sock, pane_state='alive', health='healthy', binding_source='provider-session')
        app.runtime_service.patch_runtime_state(rt, desired_state='mounted')
        self.stage(f'launched {n} ({spec.provider})')

    def mount(self):
        from ccbd.app import CcbdApp
        from ccbd.socket_client import CcbdClient, CcbdClientError
        self.app = CcbdApp(self.root)
        coord = self.app.dispatcher._residency
        coord._summary_interval_s = .15
        self.workers = coord._workers
        assert set(self.workers) == set(self.worker_names), sorted(set(self.worker_names) ^ set(self.workers))
        for w in self.workers.values():
            w.idle_s, w.min_resident_s, w.probe_interval, w.not_before = self.idle, .5, .2, 0
        self.thread = threading.Thread(target=self.app.serve_forever, kwargs={'poll_interval': .04}, daemon=True)
        self.thread.start()
        self.client = CcbdClient(self.app.paths.ccbd_socket_path)

        def mounted():
            try:
                return self.client.ping('ccbd')['diagnostics']['startup_stage'] == 'mounted'
            except (CcbdClientError, OSError, KeyError):
                return False

        started = time.monotonic()
        self.wait('mounted', mounted)
        for n in self.names:
            if n not in self.panes:
                self.launch(n)
        self.wait('workers observed', lambda: all(self.workers[n].summary['residency_state'] != 'unknown' for n in self.worker_names))
        self.mounts.append(time.monotonic() - started)

    def unmount(self):
        if self.thread:
            self.app.request_shutdown()
            self.thread.join(5)
            assert not self.thread.is_alive()
            self.thread = None

    def ask(self, token):
        started = time.monotonic()
        result = subprocess.run([sys.executable, str(REPO / 'bin/ask.py'), self.target, '--', token],
                                cwd=self.root, env=dict(os.environ, CCB_CALLER_ACTOR=self.caller), timeout=20,
                                capture_output=True, text=True, stdin=subprocess.DEVNULL)  # ask.py reads a non-tty stdin
        if result.returncode:
            # The CLI output may echo identities or the body: only its size is reported.
            raise RuntimeError(f'isolated ask failed rc={result.returncode} stdout_bytes={len(result.stdout)} stderr_bytes={len(result.stderr)}')
        self.acks.append(time.monotonic() - started)
        return started

    # -- proofs --------------------------------------------------------------------

    def sleep_proof(self):
        """Every worker rests, keeps its native session and left no child behind."""
        self.wait('resting ' + ','.join(self.worker_names), lambda: all(self.resting(n) for n in self.worker_names))
        for n in self.worker_names:
            path = self.workers[n].path
            if path.exists():
                saved = json.loads(path.read_text())
                cp = saved['checkpoint']
                assert self.sessions.setdefault(n, cp['session_id']) == cp['session_id'], 'the native session changed'
                assert saved['previous'] not in self.seen, 'a hibernation record was reused'
                self.seen.add(saved['previous'])
            for _ in range(10):  # stable across samples: no stale wake races the record
                assert self.workers[n].summary['residency_state'] in RESTING
            assert self.residency_states(n) and self.residency_states(n) <= set(RESTING), 'the queue API disagrees'
            assert int(self.tmux('display-message', '-p', '-t', self.panes[n], '#{pane_pid}')) == self.owners[n]
            assert not self.children(n)
        return {n: tree(self.owners[n]) for n in self.worker_names}

    def native_gone(self):
        return all(self.exited(n) for n in self.worker_names)

    def exited(self, n):
        return all(exited(pid, start) for pid, start in self.native.get(n, {}).items())

    def long_silence(self):
        before = {n: len(self.loop.history(n, 'task')) for n in self.names}
        time.sleep(self.silence)
        assert all(self.resting(n) for n in self.worker_names), 'a worker woke without demand'
        assert {n: len(self.loop.history(n, 'task')) for n in self.names} == before, 'the model was called during silence'
        assert self.native_gone(), 'a native pid outlived its exit'
        self.stage(f'{self.silence}s of silence: no wake, no replay, native pids gone')

    def round(self, count):
        """``count`` concurrent asks: one native request each, in order, then a receipt for each."""
        loop, target = self.loop, self.target
        before = len(loop.history(target, 'task'))
        tokens = [uuid.uuid4().hex for _ in range(count)]
        loop.expect(target, *tokens)
        loop.release.clear()
        with concurrent.futures.ThreadPoolExecutor(count) as pool:
            starts = list(pool.map(self.ask, tokens))
        self.wait('native request', lambda: len(loop.history(target, 'task')) > before)
        self.wakes.append(loop.history(target, 'task')[before].at - min(starts))
        live = {n: tree(self.owners[n]) for n in self.worker_names}
        self.native = {n: natives(self.owners[n]) for n in self.worker_names}
        assert self.native[target], 'a woken worker has no native child'
        time.sleep(self.idle + .2)  # longer than the idle time: a busy worker must not hibernate
        assert self.workers[target].summary['residency_state'] == 'resident', 'a busy worker left the resident state'
        tasks = loop.history(target, 'task')
        if len(tasks) != before + 1:
            self.shapes('single-flight', tasks[before:])
            self.shapes('metadata', loop.history(target, 'metadata')[-3:])
        assert len(tasks) == before + 1, 'more than one task ran at once'
        loop.release.set()
        sleeping = self.sleep_proof()
        assert self.native_gone(), 'a native pid outlived hibernation'
        self.mem.append((live[target], sleeping[target]))
        self.prove(tokens, before)
        self.stage(f'{count} task(s): execution, original session, caller receipt, no replay')

    def prove(self, tokens, before):
        loop, d = self.loop, self.app.dispatcher
        jobs = [j for j in d._job_store.list_agent(self.target) if j.request.body in tokens]
        unique = {j.job_id: d.get(j.job_id) for j in jobs}
        if len(unique) != len(tokens) or not all(j.status.value == 'completed' for j in unique.values()):
            print('execution', self.job_codes(list(unique.values())), flush=True)
        assert len(unique) == len(tokens) and all(j.status.value == 'completed' for j in unique.values()), 'execution incomplete'
        order = [j.request.body for j in unique.values()]
        actual = loop.history(self.target, 'task')[before:]
        assert len(actual) == len(tokens), 'native requests do not match tasks: replay or loss'
        for call, token in zip(actual, order):  # FIFO: the model saw the tasks in mailbox order
            assert call.markers == (token,), 'a request carried the wrong task'
            assert all(t in call.seen for t in self.calls), 'earlier tasks left the model context'
        self.calls.extend(order)
        replies = {j.job_id: d.get(j.job_id) for j in d._job_store.list_agent(self.caller)}
        assert len(replies) == len(self.calls) and all(j.status.value == 'completed' for j in replies.values()), 'caller receipts incomplete'
        assert len(loop.history(self.caller, 'caller')) >= len(self.calls), 'the caller model was not asked for a receipt'

    def restart(self):
        """A separate CCBD process adopts the resting workers; tmux and the providers stay."""
        loop, target = self.loop, self.target
        before = len(loop.history(target, 'task'))
        token = uuid.uuid4().hex
        loop.expect(target, token)
        records = {n: json.loads(self.workers[n].path.read_text()) for n in self.worker_names}
        generation = {n: record['binding']['daemon'] for n, record in records.items()}
        previous = {n: record['previous'] for n, record in records.items()}
        self.unmount()
        state = self.root / 'replacement.json'
        state.write_text(json.dumps(dict(owners=self.owners, panes=self.panes, token=token)))
        started = time.monotonic()
        result = subprocess.run([sys.executable, __file__, '--replacement', str(state), '--idle', str(self.idle),
                                 *(part for n, p, m in self.actors for part in ('--actor', f'{n}={p}:{m}'))],
                                cwd=self.root, stdin=subprocess.DEVNULL, timeout=90)
        self.restarts.append(time.monotonic() - started)
        assert result.returncode == 0, f'the replacement daemon exited {result.returncode}'
        call, = loop.history(target, 'task')[before:]
        assert call.markers == (token,) and all(t in call.seen for t in self.calls)
        self.calls.append(token)
        self.mount()
        for n in self.worker_names:
            saved = json.loads(self.workers[n].path.read_text())
            assert saved['binding']['daemon'] > generation[n], 'no new daemon generation'
            assert saved['checkpoint']['session_id'] == self.sessions[n], 'the native session changed'
            if saved['previous'] != previous[n]:  # woken by the replacement: the instance that exited is a new one
                assert saved['previous'] not in self.seen, 'a hibernation record was reused'
                self.seen.add(saved['previous'])
        self.stage('independent CCBD restart adopted the sleeping workers')

    def adopt(self, state):
        """The replacement daemon: mount over the running panes, run one task, hibernate, unmount."""
        self.owners, self.panes = state['owners'], state['panes']
        assert set(self.panes) == set(self.owners) == set(self.names), 'the parent did not name every running pane'
        self.environment()
        try:
            self.mount()  # every pane is running: nothing is launched a second time
            self.ask(state['token'])
            d = self.app.dispatcher

            def completed():
                job = d.latest_for_agent(self.target)
                return job and job.request.body == state['token'] and job.status.value == 'completed'

            self.wait('replacement task completed', completed)
            self.sleep_proof()
        finally:
            self.unmount()

    def cancel(self):
        loop = self.loop
        loop.cancelling = True
        before = len(loop.history(self.target, 'task'))
        token = uuid.uuid4().hex
        loop.expect(self.target, token)
        others = [n for n in self.worker_names if n != self.target]
        records = {n: self.workers[n].path.read_bytes() for n in others if self.workers[n].path.exists()}
        self.ask(token)
        self.wait('cancellable request', lambda: len(loop.history(self.target, 'task')) > before)
        d = self.app.dispatcher
        job = d.latest_for_agent(self.target)
        assert job.request.body == token and job.status.value == 'running'
        self.client.cancel(job.job_id)
        assert d.get(job.job_id).status.value == 'cancelled'
        self.wait('native stream cancelled', loop.disconnected.is_set, timeout=8)
        assert len(loop.history(self.target, 'task')) == before + 1
        loop.cancelling = False
        self.wait('cancelled worker resting', lambda: self.resting(self.target))
        saved = json.loads(self.workers[self.target].path.read_text())
        assert saved['checkpoint']['session_id'] == self.sessions[self.target] and saved['previous'] not in self.seen
        self.seen.add(saved['previous'])
        assert all(self.workers[n].path.read_bytes() == records[n] for n in others), 'a cancelled task reached the caller'
        self.round(1)
        assert len(loop.history(self.target, 'task')) == before + 2 and d.get(job.job_id).status.value == 'cancelled'
        self.stage('cancelled task never completed and left no receipt')

    def wrong_session(self):
        """Only the disposable record is changed: a foreign checkpoint claims nothing."""
        worker, loop = self.workers[self.target], self.loop
        before = len(loop.history(self.target, 'task'))
        token = uuid.uuid4().hex
        loop.expect(self.target, token)
        saved = json.loads(worker.path.read_text())
        saved['checkpoint']['session_id'] = 'f' * 32
        worker.path.write_text(json.dumps(saved))
        self.ask(token)
        d = self.app.dispatcher
        self.wait('foreign checkpoint refused', lambda: d._residency.observation_for(self.target).get('reason') == 'activation_failed', timeout=10)
        job = d.latest_for_agent(self.target)
        assert job.request.body == token and job.status.value in ('accepted', 'queued'), 'a refused task was claimed'
        assert len(loop.history(self.target, 'task')) == before and not self.children(self.target), 'a refused task reached the model'
        self.client.cancel(job.job_id)
        assert d.get(job.job_id).status.value == 'cancelled'
        self.stage('foreign checkpoint refused without a native request')

    # -- orchestration ---------------------------------------------------------------

    def environment(self):
        """What the daemon, the ask CLI and the launchers read here; the replacement sets it again after env -i."""
        os.environ.update(CCB_TMUX_SOCKET_PATH=self.sock, CCB_CCBD_IDLE_FULL_HEARTBEAT_INTERVAL_S='0.1',
                          CCB_TEST_ROOTS=str(self.root), CCB_SOURCE_ALLOWED_ROOTS=str(self.root))

    def run(self, quick=False):
        self.environment()
        self.write_config()
        from project_command_trust import approve_project_commands
        approve_project_commands(self.root)
        try:
            self.mount()
            if self.actors[1][2] == 'ondemand':
                assert not self.children(self.target), 'an ondemand worker started a native child before its first task'
                self.stage('ondemand worker has no native child before its first task')
            self.round(1)  # first task: wake, one native request, execution, receipt, hibernation
            self.long_silence()
            self.round(1)  # resume with the earlier token still in the model context
            self.restart()
            self.round(1 if quick else self.rounds)  # single-flight FIFO under concurrent asks
            if not quick:
                if self.cancel_scenario:
                    self.cancel()
                self.wrong_session()
            print('tasks', len(self.calls), 'instances', len(self.seen), 'caller model turns', len(self.loop.history(self.caller, 'caller')),
                  'mount s', [round(x, 2) for x in self.mounts], 'CLI ms', [round(x * 1000) for x in self.acks],
                  'first model ms', [round(x * 1000) for x in self.wakes], 'restart s', [round(x, 2) for x in self.restarts],
                  'PSS/SwapPss KiB live and resting', self.mem,
                  'median reduction %', round(statistics.median(1 - b[0] / a[0] for a, b in self.mem) * 100, 2), flush=True)
        finally:
            self.loop.release.set()
            self.loop.cancelling = False
            try:
                self.unmount()
            finally:
                if self.panes:
                    subprocess.run(['tmux', '-S', self.sock, 'kill-server'], capture_output=True, timeout=3)


def parse():
    parser = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    parser.add_argument('--alpha', default=OMP, help='provider of the calling actor, PROVIDER[:MODE] (default omp)')
    parser.add_argument('--beta', default=PI, help='provider of the asked actor, PROVIDER[:MODE] (default pi)')
    parser.add_argument('--actor', action='append', default=[], metavar='NAME=PROVIDER[:MODE]',
                        help='extra or replaced actor mapping, repeatable (three-actor callbacks)')
    parser.add_argument('--modes', default='ondemand', choices=MODES,
                        help='residency mode of every worker without its own (default ondemand; auto is the resident-from-launch mode)')
    parser.add_argument('--legacy-omp', action='store_true',
                        help='OMP auto workers use the M5 CCB_OMP_WORKER=1 contract instead of CCB_RESIDENCY')
    parser.add_argument('--quick', action='store_true', help='wake, sleep, resume and restart only')
    parser.add_argument('--rounds', type=int, default=3, help='concurrent asks of the FIFO round')
    parser.add_argument('--idle', type=float, default=.65, help='idle seconds before a worker hibernates')
    parser.add_argument('--silence', type=float, default=2., help='seconds to watch a resting worker for stale wakes')
    parser.add_argument('--deadline', type=float, default=240., help='whole-run budget in seconds')
    parser.add_argument('--root', help='existing directory for the unique temporary project root')
    parser.add_argument('--keep', action='store_true', help='keep the temporary project root')
    parser.add_argument('--no-cancel', action='store_true', help='skip the cancelled-task scenario')
    parser.add_argument('--replacement', help=argparse.SUPPRESS)  # internal: state written by the parent
    return parser.parse_args()


def main(cls=Residency):
    """Run ``cls(root, loop, actors, ...)`` inside the isolated namespace; a subclass may override ``run``."""
    args = parse()
    if args.replacement:  # the parent named every actor
        actors = [settings_of(text, args.modes) for text in args.actor]
    else:
        actors = [settings_of(f'alpha={args.alpha}', args.modes), settings_of(f'beta={args.beta}', args.modes),
                  *(settings_of(text, args.modes) for text in args.actor)]
    names = [name for name, _, _ in actors]
    assert len(set(names)) == len(names) and len(names) >= 2, 'actor names must be unique and at least two'
    # /sys/class/net may still show the host interfaces; /proc/net/dev belongs to the namespace.
    interfaces = [line.split(':')[0].strip() for line in Path('/proc/net/dev').read_text().splitlines()[2:]]
    isolated = all(name == 'lo' for name in interfaces)
    if args.replacement:
        # Strict: an orphan of the PID-1 parent, in its namespace, for the state it wrote inside the isolated HOME.
        state, home = Path(args.replacement).resolve(), Path(os.environ.get('HOME') or '').resolve()
        synthetic = home.name.startswith('r-') and (home / '.ccb/ccb.config').is_file()
        if os.getppid() != 1 or not isolated or not synthetic or state.parent != home:
            raise SystemExit('replacement requires the isolated parent, its HOME and a state file inside it')
    elif os.getpid() != 1 or not isolated:
        raise SystemExit('requires isolated PID and network namespaces')
    if args.root and not Path(args.root).is_dir():
        raise SystemExit('--root must be an existing directory')
    root = (Path(args.replacement).resolve().parent if args.replacement
            else Path(tempfile.mkdtemp(prefix='r-', dir=args.root))).resolve()
    path = os.environ['PATH']
    os.environ.clear()
    os.environ.update(PATH=path, HOME=str(root), LANG='C.UTF-8', TERM='xterm-256color', TMPDIR=str(root),
                      TMUX_TMPDIR=str(root), XDG_RUNTIME_DIR=str(root), PYTHONDONTWRITEBYTECODE='1', NO_UPDATE_NOTIFIER='1')
    os.chdir(root)
    try:
        if args.replacement:
            Residency(root, None, actors, idle=args.idle).adopt(json.loads(Path(args.replacement).read_text()))
        else:
            with Loopback() as loop:
                cls(root, loop, actors, idle=args.idle, silence=1. if args.quick else args.silence,
                    rounds=args.rounds, deadline=args.deadline, legacy_omp=args.legacy_omp,
                    cancel=not args.no_cancel).run(quick=args.quick)
    finally:
        if not args.replacement and not args.keep:
            shutil.rmtree(root, ignore_errors=True)


if __name__ == '__main__':
    main()
