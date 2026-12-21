"""Opt-in Linux multi-project residency smoke.

Run inside an isolated PID and network namespace, exactly like test/residency_smoke.py::

    unshare -Urnpf --mount-proc env -i PATH="$PATH" .venv/bin/python test/residency_projects_smoke.py
    ... test/residency_projects_smoke.py --alpha pi --beta omp          # the reversed pair
    ... test/residency_projects_smoke.py --alpha codex --beta pi --quick

Two synthetic projects of one user run at once. Each is its own subprocess with
its own HOME, tmux server, CCBD daemon, records and model loopback, is configured
with the same agent names and providers, and is driven by the ``Residency``
harness of test/residency_smoke.py. The projects share one ``XDG_RUNTIME_DIR``
and nothing else, which is what independent projects of one user share on a
host: the activation budget, the real ``SlotBudget`` of lock files that every
project daemon draws from.

Proven: every project owns its daemon, records, tmux server and supervisor
sockets; projects asking their same-named worker at the same time each run only
their own task and keep their own session; with every host slot held elsewhere
each project waits with its worker asleep and no model request, and one released
slot serves every waiting project; a task cancelled while it waits never wakes
its worker, before or after the budget frees; a slot held by a process that died
is dropped by the kernel and serves the next waiting project.

Inter-project routing is not a feature of ``ask``. The real CLI refuses
``--project`` naming another project, ``--project`` from outside any project and
a caller runtime that belongs to another project, and no trace of a refused ask
reaches either daemon. The one route into another project is a caller that
declares it as its own (``CCB_CALLER_PROJECT_ROOT`` and ``CCB_CALLER_PROJECT_ID``,
what the launcher exports to a provider runtime); that ask is served by the
declared project alone.
"""
from __future__ import annotations

import argparse
import concurrent.futures
from hashlib import sha256
from itertools import combinations
import json
import os
from pathlib import Path
import select
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from uuid import uuid4

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / 'lib'))
sys.path.insert(0, str(REPO / 'test'))

from residency_loopback import Loopback  # noqa: E402
from residency_smoke import MODES, OMP, PI, RESTING, Residency, natives, redact, settings_of  # noqa: E402

NAMES = ('west', 'east')
LOCAL = 'ask is project-local; '
REFUSAL = {
    'another': LOCAL + '--project cannot target another .ccb project',
    'outside': LOCAL + '--project cannot select a CCB project from outside that project',
    'runtime': LOCAL + 'caller runtime belongs to another .ccb project',
}


def token():
    return uuid4().hex


def environment(root, runtime):
    """A caller's whole environment: no inherited CCB state, a private HOME and temp dir, one shared runtime dir."""
    return dict(PATH=os.environ['PATH'], HOME=str(root), LANG='C.UTF-8', TERM='xterm-256color', TMPDIR=str(root),
                TMUX_TMPDIR=str(root), XDG_RUNTIME_DIR=str(runtime), PYTHONDONTWRITEBYTECODE='1', NO_UPDATE_NOTIFIER='1')


def isolated():
    """PID 1 of a PID namespace whose only interface is the loopback; sysfs may still list the host's."""
    try:
        names = {name.decode() if isinstance(name, bytes) else name for _, name in socket.if_nameindex()}
    except OSError:
        names = {line.split(':')[0].strip() for line in Path('/proc/net/dev').read_text().splitlines()[2:]}
    return os.getpid() == 1 and names == {'lo'}


def fingerprint(path):
    """A checkpoint's content as a short digest, or None without a record."""
    return sha256(path.read_bytes()).hexdigest()[:16] if path.exists() else None


def tasks_of(state):
    """The model requests of one project's state that carried a task."""
    return [call for call in state['calls'] if call[1] == 'task']


class Project(Residency):
    """One project in its own process: the common harness plus the operations the host drives."""

    def __init__(self, name, root, loop, actors, *, idle, deadline, legacy_omp):
        super().__init__(root, loop, actors, idle=idle, deadline=deadline, legacy_omp=legacy_omp)
        self.name, self.pending = name, None  # (token, native task requests before it): the task in flight

    def stage(self, label):
        print(f'[{self.name}]', round(time.monotonic() - self.start, 2), label, flush=True)

    def setup(self):
        """The harness's own setup, inlined as its owner asked: environment, config, approval, mount."""
        os.environ.update(CCB_TMUX_SOCKET_PATH=self.sock, CCB_CCBD_IDLE_FULL_HEARTBEAT_INTERVAL_S='0.1',
                          CCB_TEST_ROOTS=str(self.root), CCB_SOURCE_ALLOWED_ROOTS=str(self.root))
        self.write_config()
        from project_command_trust import approve_project_commands
        approve_project_commands(self.root)
        self.mount()
        if self.actors[1][2] == 'ondemand':
            assert not self.children(self.target), 'an ondemand worker started a native child before its first task'
        return self.state()

    def cli(self, *args, cwd=None, **extra):
        """The real ask CLI as this project's caller runs it: (return code, stderr)."""
        result = subprocess.run([sys.executable, str(REPO / 'bin/ask.py'), *args], cwd=str(cwd or self.root),
                                env=dict(os.environ, CCB_CALLER_ACTOR=self.caller, **extra), stdin=subprocess.DEVNULL,
                                timeout=20, capture_output=True, text=True)
        return result.returncode, result.stderr

    def expect(self, tokens):
        """Register every project's tokens here too, so a task that leaked into this project counts as a task."""
        self.loop.expect(self.target, *tokens)

    def asks(self, count):
        """The harness's own round: ``count`` concurrent asks through this project's CLI."""
        self.round(count)
        return self.summary()

    def begin(self, token):
        """Ask through the CLI with the model's answer held; returns once this project's worker asked for the task."""
        loop, target = self.loop, self.target
        before = len(loop.history(target, 'task'))
        loop.expect(target, token)
        loop.release.clear()
        self.ask(token)
        self.wait('native request', lambda: any(call.markers == (token,) for call in loop.history(target, 'task')[before:]))
        self.native = {n: natives(self.owners[n]) for n in self.worker_names}
        assert self.children(target) and self.workers[target].summary['residency_state'] == 'resident', 'the woken worker is not resident'
        self.pending = token, before
        return self.state()

    def finish(self):
        """Answer the held task, then the harness's own proofs: hibernation, one native request, one receipt."""
        token, before = self.pending
        self.pending = None
        self.loop.release.set()
        self.sleep_proof()
        assert self.native_gone(), 'a native pid outlived hibernation'
        self.prove([token], before)
        self.stage('held task answered: execution, original session, caller receipt, no replay')
        return self.summary()

    def defer(self, token):
        """Ask through the CLI and wait for the host budget to defer the activation; the worker stays asleep."""
        loop, target, d = self.loop, self.target, self.app.dispatcher
        before = len(loop.history(target, 'task'))
        loop.expect(target, token)
        self.ask(token)

        def waiting():
            observed = d._residency.observation_for(target)
            return observed['reason'] == 'budget_wait' and observed.get('detail') == 'host:busy'

        self.wait('host budget wait', waiting, timeout=10)
        jobs = {j.job_id: d.get(j.job_id) for j in d._job_store.list_agent(target) if j.request.body == token}
        assert len(jobs) == 1 and next(iter(jobs.values())).status.value in ('accepted', 'queued'), 'a deferred task was claimed'
        assert not self.children(target) and len(loop.history(target, 'task')) == before, 'a deferred task reached the model'
        self.pending = token, before
        return self.state()

    def settle(self, token=None, before=None):
        """The task this project owes then ran exactly once and its worker hibernated again."""
        if token is None:
            token, before = self.pending
        self.pending = None
        loop, target, d = self.loop, self.target, self.app.dispatcher
        self.wait('native request', lambda: any(call.markers == (token,) for call in loop.history(target, 'task')[before:]))
        self.native = {n: natives(self.owners[n]) for n in self.worker_names}
        jobs = {j.job_id for j in d._job_store.list_agent(target) if j.request.body == token}

        def completed():
            return jobs and all(d.get(job_id).status.value == 'completed' for job_id in jobs)

        self.wait('task completed', completed)
        self.sleep_proof()
        assert self.native_gone(), 'a native pid outlived hibernation'
        self.prove([token], before)
        self.stage('task answered: one native request, execution, receipt, hibernation')
        return self.summary()

    def cancel_deferred(self, token):
        """Cancel the deferred task through the real CLI."""
        d = self.app.dispatcher
        jobs = {j.job_id for j in d._job_store.list_agent(self.target) if j.request.body == token}
        assert len(jobs) == 1, 'the deferred task is not in the job store'
        job_id = next(iter(jobs))
        code, err = self.cli('cancel', job_id)
        assert code == 0, f'cancel CLI rc={code} stderr_bytes={len(err)}'
        assert d.get(job_id).status.value == 'cancelled'
        self.pending = None
        return self.state()

    def watch(self, seconds, token=None):
        """Sample this project for ``seconds``: children, states, reasons, new model requests and one job's statuses.

        The job store keeps every row a job ever had: ``rows`` lists them all for the
        diagnosis, ``job`` holds the job's latest status, which is what the proof reads.
        """
        d, loop, end = self.app.dispatcher, self.loop, time.monotonic() + seconds
        calls, tasks = len(loop.history()), len(loop.history(self.target, 'task'))
        caller = self.workers[self.caller].path if self.caller in self.workers else None
        record = dict(children={n: 0 for n in self.worker_names}, states={n: set() for n in self.worker_names},
                      reasons=set(), job=set(), rows=set(), caller=caller.read_bytes() if caller and caller.exists() else None)
        while True:
            for n in self.worker_names:
                record['children'][n] = max(record['children'][n], len(self.children(n)))
                record['states'][n].add(self.workers[n].summary['residency_state'])
            record['reasons'].add(d._residency.observation_for(self.target)['reason'])
            if token is not None:
                record['rows'].update(j.status.value for j in d._job_store.list_agent(self.target) if j.request.body == token)
                record['job'].update(self.latest(self.target, token))
            if time.monotonic() >= end:
                break
            time.sleep(.02)
        return dict(target=self.target, children=record['children'], states={n: sorted(seen) for n, seen in record['states'].items()},
                    reasons=sorted(record['reasons']), job=sorted(record['job']), rows=sorted(record['rows']),
                    calls=len(loop.history()) - calls, tasks=len(loop.history(self.target, 'task')) - tasks,
                    caller_woken=(caller.read_bytes() if caller and caller.exists() else None) != record['caller'])

    def refuse(self, kind, other, token):
        """One ask the real CLI must refuse: ``kind`` names the cross-project route, ``other`` the other project's root."""
        from project.discovery import find_nearest_project_anchor
        routes = {
            'another': (('--project', other, self.target, '--', token), self.root, {}),
            'outside': (('--project', other, self.target, '--', token), Path(other).parent, {}),
            'runtime': ((self.target, '--', token), self.root,
                        {'CCB_CALLER_RUNTIME_DIR': str(Path(other) / '.ccb' / 'agents' / self.caller / 'provider-runtime'
                                                       / self.app.registry.spec_for(self.caller).provider)}),
        }
        args, cwd, extra = routes[kind]
        if kind == 'outside':
            assert find_nearest_project_anchor(cwd) is None, 'the base directory lies inside a project'
        self.loop.expect(self.target, token)
        code, err = self.cli(*args, cwd=cwd, **extra)
        return dict(code=code, refused=REFUSAL[kind] in err)

    def route(self, token, root, project_id):
        """The one supported route into another project: this project's directory, a caller declaring that project."""
        loop, target = self.loop, self.target
        loop.expect(target, token)
        code, err = self.cli(target, '--', token, CCB_CALLER_PROJECT_ROOT=root, CCB_CALLER_PROJECT_ID=project_id)
        assert code == 0, f'declared-caller ask rc={code} stderr_bytes={len(err)}'
        return self.find(token)

    def latest(self, agent, token=None):
        """Latest status of each job of ``agent``, or of only those whose body is ``token``."""
        d = self.app.dispatcher
        ids = {j.job_id for j in d._job_store.list_agent(agent) if token is None or j.request.body == token}
        return {d.get(job_id).status.value for job_id in ids}

    def find(self, token):
        """Where a token left a trace in this project: job statuses and model request kinds."""
        return dict(jobs=sorted({status for n in self.names for status in self.latest(n, token)}),
                    calls=sorted(call.kind for call in self.loop.history() if token in call.seen))

    def sockets(self, n):
        """Control socket paths of ``n``'s supervisor, from the session sidecar the real launcher wrote."""
        from provider_core.pathing import session_filename_for_agent
        spec = self.app.registry.spec_for(n)
        data = json.loads((self.app.paths.ccb_dir / session_filename_for_agent(spec.provider, n)).read_text())
        return [value for key, value in data.items() if key.endswith('_socket') and isinstance(value, str)]

    def state(self):
        """Counts, states and identities for the host to compare across projects; none of it is printed."""
        d, app, loop = self.app.dispatcher, self.app, self.loop
        observed = d._residency.observation_for(self.target)
        workers = {}
        for n in self.worker_names:
            path = self.workers[n].path
            saved = json.loads(path.read_text()) if path.exists() else None
            workers[n] = dict(state=self.workers[n].summary['residency_state'], reason=self.workers[n].summary.get('residency_reason'),
                              children=sorted(self.children(n)), pane=self.owners[n], record=fingerprint(path),
                              session=saved['checkpoint']['session_id'] if saved and saved.get('checkpoint') else None)
        project, host = d._residency._budgets()
        lease = json.loads(Path(d._layout.ccbd_lease_path).read_text())
        return dict(
            agents=self.names, target=self.target, caller=self.caller, workers=workers,
            observation=[observed['reason'], observed.get('detail')],
            jobs={n: sorted(self.latest(n)) for n in self.names},
            calls=[(call.actor, call.kind, call.markers, call.seen) for call in loop.history()],
            panes=self.tmux('list-panes', '-a', '-F', '#{pane_pid} #{@ccb_agent}').splitlines(),
            sockets=sorted({value for n in self.worker_names for value in self.sockets(n)}),
            identity=[d._layout.project_id, str(app.paths.ccbd_socket_path), lease['ccbd_pid'], lease['generation']],
            budget=[str(project._directory), str(host._directory)], tasks=len(self.calls), instances=len(self.seen))

    def summary(self):
        """Counts the host prints at the end."""
        return dict(tasks=len(self.calls), instances=len(self.seen), mount_s=[round(x, 2) for x in self.mounts],
                    cli_ms=[round(x * 1000) for x in self.acks], first_model_ms=[round(x * 1000) for x in self.wakes])

    def close(self):
        """The harness's own teardown: release the model, stop the daemon, end this project's tmux server."""
        self.loop.release.set()
        try:
            self.unmount()
        finally:
            if self.panes:
                subprocess.run(['tmux', '-S', self.sock, 'kill-server'], capture_output=True, timeout=3)


class Link:
    """The host's command pipe to one project process; a reader thread hands each reply to its caller."""

    def __init__(self, name, command, env):
        received, send = os.pipe()
        reply, replied = os.pipe()
        self.name, self.lock, self.waiting, self.count = name, threading.Lock(), {}, 0
        self.process = subprocess.Popen(command(received, replied), env=env, stdin=subprocess.DEVNULL,
                                        pass_fds=(received, replied))
        os.close(received)
        os.close(replied)
        self.commands = os.fdopen(send, 'w', buffering=1)
        threading.Thread(target=self._read, args=(os.fdopen(reply, 'r'),), daemon=True).start()

    def _read(self, stream):
        for line in stream:
            reply = json.loads(line)
            waiting = self.waiting.pop(reply['id'], None)
            if waiting is not None and not waiting.done():
                waiting.set_result(reply)
        for waiting in list(self.waiting.values()):
            waiting.set_exception(ConnectionError(f'{self.name} project process closed its link'))
        self.waiting.clear()

    def call(self, op, timeout=120, **fields):
        with self.lock:
            self.count += 1
            waiting = concurrent.futures.Future()
            self.waiting[self.count] = waiting
            self.commands.write(json.dumps(dict(id=self.count, op=op, fields=fields)) + '\n')
        reply = waiting.result(timeout)
        if not reply['ok']:
            raise AssertionError(f'{self.name}: {op} failed: {reply["error"]}')
        return reply['result']

    def stop(self, root):
        """End this project's process and, should it have failed to, its tmux server."""
        try:
            self.process.wait(20)
        except subprocess.TimeoutExpired:
            self.process.terminate()
            try:
                self.process.wait(5)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(5)
        self.commands.close()
        subprocess.run(['tmux', '-S', str(root / 'test.sock'), 'kill-server'], capture_output=True, timeout=5)


class Host:
    """The orchestrator: the projects, the host budget they share and every proof across them."""

    def __init__(self, args):
        from ccbd.services.dispatcher_runtime.residency_runtime.budget import SlotBudget, host_budget_directory
        self.args, self.links, self.holder, self.start = args, {}, None, time.monotonic()
        self.names = list(NAMES) if args.projects == 2 else [f'p{index}' for index in range(args.projects)]
        self.base = Path(tempfile.mkdtemp(prefix='rp-', dir=args.root)).resolve()
        self.runtime = self.base / 'runtime'
        self.runtime.mkdir(mode=0o700)
        self.roots = {name: self.base / name for name in self.names}
        for root in self.roots.values():
            root.mkdir()
        os.environ['XDG_RUNTIME_DIR'] = str(self.runtime)
        self.budget = SlotBudget(host_budget_directory(), slots=self.slots)

    @property
    def slots(self):
        from ccbd.services.dispatcher_runtime.residency_runtime.budget import HOST_ACTIVATION_SLOTS_PER_USER
        return HOST_ACTIVATION_SLOTS_PER_USER

    def stage(self, label):
        print(round(time.monotonic() - self.start, 2), label, flush=True)

    def spawn(self, name):
        args = self.args

        def command(received, replied):
            return [sys.executable, __file__, '--child', name, '--project-root', str(self.roots[name]), '--runtime', str(self.runtime),
                    '--cmd-fd', str(received), '--rep-fd', str(replied), '--alpha', args.alpha, '--beta', args.beta,
                    '--modes', args.modes, '--idle', str(args.idle), '--deadline', str(args.deadline),
                    *(part for text in args.actor for part in ('--actor', text)), *(('--legacy-omp',) if args.legacy_omp else ())]

        return Link(name, command, environment(self.roots[name], self.runtime))

    def both(self, op, timeout=120, **fields):
        """One operation in every project at once; a field may be a callable of the project name."""
        def run(name):
            return self.links[name].call(op, timeout, **{key: value(name) if callable(value) else value for key, value in fields.items()})

        with concurrent.futures.ThreadPoolExecutor(len(self.links)) as pool:
            return dict(zip(self.links, pool.map(run, self.links)))

    def held(self, count):
        """``count`` host slots held by this process through the real budget."""
        leases = []
        for _ in range(count):
            lease = self.budget.try_acquire()
            assert lease is not None, 'the host budget had no free slot to hold'
            leases.append(lease)
        return leases

    def spawn_holder(self):
        """A separate process holding one host slot until it is terminated."""
        assert self.slots >= 2, 'the holder phase needs a slot besides the host\'s own'
        holder = subprocess.Popen([sys.executable, __file__, '--hold'], env=environment(self.base, self.runtime),
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        assert select.select([holder.stdout], [], [], 30)[0] and holder.stdout.readline().strip() == 'held', 'the holder took no host slot'
        return holder

    # -- proofs ----------------------------------------------------------------------

    def independent(self, states):
        """Each project owns its daemon, records, tmux server and supervisor sockets; only the host budget is shared."""
        for name, state in states.items():
            assert sorted(line.split()[1] for line in state['panes']) == sorted(state['agents']), 'a tmux server serves another project'
            assert not tasks_of(state) and all(not worker['children'] for worker in state['workers'].values()), 'a worker woke without demand'
        for a, b in combinations(self.names, 2):
            mine, theirs = states[a], states[b]
            assert mine['identity'][:2] != theirs['identity'][:2] and mine['identity'][2:] != theirs['identity'][2:], 'two projects share a daemon'
            assert not set(mine['sockets']) & set(theirs['sockets']), 'two projects share a supervisor socket'
            assert not {line.split()[0] for line in mine['panes']} & {line.split()[0] for line in theirs['panes']}, 'two projects share a pane'
            assert mine['budget'][0] != theirs['budget'][0], 'two projects share a project budget'
        assert len({state['budget'][1] for state in states.values()}) == 1, 'the projects do not share one host budget'
        assert next(iter(states.values()))['budget'][1] == str(self.budget._directory), 'the host budget is not the one the host holds'
        self.stage(f'{len(states)} projects: own daemon, records, tmux server and supervisor sockets; one host budget')

    def overlap(self):
        """Every project asks its worker at once and holds the task: each worker runs only its own project's task."""
        tokens = {name: token() for name in self.names}
        self.both('expect', tokens=list(tokens.values()))
        busy = self.both('begin', token=tokens.__getitem__)
        for name, state in busy.items():
            worker = state['workers'][state['target']]
            tasks = tasks_of(state)
            assert worker['state'] == 'resident' and worker['children'], 'a worker is not running the held task'
            assert [call[2] for call in tasks] == [[tokens[name]]] and all(call[3] == [tokens[name]] for call in tasks), \
                "another project's task reached this project's model"
            for other, peer in busy.items():
                if other != name:
                    assert not set(worker['children']) & set(peer['workers'][peer['target']]['children']), 'two projects share a native process'
        self.stage(f'{len(busy)} projects resident at once, each on its own task')
        self.both('finish')
        resting = self.both('state')
        assert len({state['workers'][state['target']]['session'] for state in resting.values()}) == len(resting), \
            'same-named agents of two projects share a native session'
        self.stage('every worker hibernated on its own session')

    def contention(self):
        """With every host slot held elsewhere each project defers; one released slot then serves every waiting project."""
        tokens = {name: token() for name in self.names}
        self.both('expect', tokens=list(tokens.values()))
        leases = self.held(self.slots)
        try:
            waiting = self.both('defer', token=tokens.__getitem__)
            for name, state in waiting.items():
                worker = state['workers'][state['target']]
                assert state['observation'] == ['budget_wait', 'host:busy'], 'the host budget did not defer the activation'
                assert worker['state'] in RESTING and not worker['children'], 'a worker woke while the host budget was held'
            self.stage(f'host budget held: {len(waiting)} projects wait with their workers asleep')
            leases.pop().release()
            self.both('settle')
        finally:
            for lease in leases:
                lease.release()
        self.stage('one released host slot served every waiting project')

    def cancelled(self):
        """A task cancelled while it waits for the host budget wakes nothing, before or after the budget frees."""
        a, b = self.names[:2]
        doomed, live = token(), token()
        self.both('expect', tokens=[doomed, live])
        lease, self.holder = self.held(1)[0], self.spawn_holder()
        try:
            waiting = self.links[a].call('defer', token=doomed)
            assert waiting['observation'] == ['budget_wait', 'host:busy']
            self.links[a].call('cancel_deferred', token=doomed)
            with concurrent.futures.ThreadPoolExecutor(2) as pool:
                watched = pool.submit(self.links[a].call, 'watch', seconds=6, token=doomed)
                waiting = self.links[b].call('defer', token=live)
                assert waiting['observation'] == ['budget_wait', 'host:busy'], 'a cancelled task gave up a host slot it never held'
                self.holder.terminate()
                self.holder.wait(10)
                self.links[b].call('settle')
                seen = watched.result()
            target = seen['target']
            print('cancelled task watch', seen, flush=True)  # agent names, counts and statuses only
            assert seen['children'][target] == 0 and not {'waking', 'resident'} & set(seen['states'][target]), 'the cancelled task woke a worker'
            assert seen['tasks'] == 0, 'the cancelled task reached the model'
            assert seen['job'] == ['cancelled'], 'the cancelled task is not cancelled'
            assert not seen['caller_woken'], 'the cancelled task reached the caller'
        finally:
            lease.release()
            if self.holder.poll() is None:
                self.holder.terminate()
                self.holder.wait(10)
        self.stage("cancelled task: no wake once the budget freed; the dead holder's slot served the next project")

    def routing(self):
        """What the real CLI does with an ask meant for another project: every route is refused but a declared caller."""
        a, b = self.names[:2]
        others = {a: str(self.roots[b]), b: str(self.roots[a])}
        probes = [('another', a)] if self.args.quick else [('another', a), ('runtime', a), ('outside', a), ('another', b), ('runtime', b)]
        for kind, name in probes:
            probe = token()
            self.both('expect', tokens=[probe])
            before = self.both('state')
            answer = self.links[name].call('refuse', kind=kind, other=others[name], token=probe)
            assert answer['code'] != 0 and answer['refused'], f'the CLI did not refuse a cross-project ask: {kind}'
            after = self.both('state')
            for other in self.names:
                assert self.links[other].call('find', token=probe) == dict(jobs=[], calls=[]), 'a refused ask left a trace'
                assert (tasks_of(after[other]) == tasks_of(before[other]) and after[other]['jobs'] == before[other]['jobs']), 'a refused ask changed a project'
        self.stage(f'cross-project asks refused by the CLI: {len(probes)}')
        declared = token()
        self.both('expect', tokens=[declared])
        target = self.links[b].call('state')
        self.links[a].call('route', token=declared, root=str(self.roots[b]), project_id=target['identity'][0])
        self.links[b].call('settle', token=declared, before=len(tasks_of(target)))
        assert self.links[a].call('find', token=declared) == dict(jobs=[], calls=[]), "a declared caller's ask reached the project it was typed in"
        self.stage('a caller declaring the other project was served there and nowhere else')

    # -- orchestration ------------------------------------------------------------------

    def run(self):
        try:
            for name in self.names:
                self.links[name] = self.spawn(name)
            self.independent(self.both('setup'))
            self.overlap()
            self.contention()
            self.cancelled()
            self.routing()
            final = self.both('asks', count=1)
            print('projects', len(self.links), 'tasks', {name: r['tasks'] for name, r in final.items()},
                  'instances', {name: r['instances'] for name, r in final.items()},
                  'mount s', {name: r['mount_s'] for name, r in final.items()},
                  'CLI ms', {name: r['cli_ms'] for name, r in final.items()},
                  'elapsed s', round(time.monotonic() - self.start, 1), flush=True)
        finally:
            self.close()

    def close(self):
        for link in self.links.values():
            try:
                link.call('close', timeout=40)
            except Exception:
                pass  # the process is ended below whatever happened to it
        for link in self.links.values():
            link.stop(self.roots[link.name])
        if self.holder is not None and self.holder.poll() is None:
            self.holder.terminate()
            self.holder.wait(10)


def hold():
    """A separate process: one host slot, held through the real budget until the host terminates it."""
    from ccbd.services.dispatcher_runtime.residency_runtime.budget import HOST_ACTIVATION_SLOTS_PER_USER, SlotBudget, host_budget_directory
    lease = SlotBudget(host_budget_directory(), slots=HOST_ACTIVATION_SLOTS_PER_USER).try_acquire()
    print('held' if lease is not None else 'free', flush=True)
    sys.stdin.readline()  # never returns: the host ends this process, and the kernel its lock


def serve(args):
    """One project process: its own environment, the harness, then the host's operations until ``close``."""
    assert os.getppid() == 1, 'a project must run directly under the namespace init'
    root = Path(args.project_root).resolve()
    env = environment(root, args.runtime)
    os.environ.clear()
    os.environ.update(env)
    os.chdir(root)
    actors = [settings_of(f'alpha={args.alpha}', args.modes), settings_of(f'beta={args.beta}', args.modes),
              *(settings_of(text, args.modes) for text in args.actor)]
    names = [name for name, _, _ in actors]
    assert len(set(names)) == len(names) and len(names) >= 2, 'actor names must be unique and at least two'
    with Loopback() as loop:
        project = Project(args.child, root, loop, actors, idle=args.idle, deadline=args.deadline, legacy_omp=args.legacy_omp)
        commands, replies = os.fdopen(args.cmd_fd), os.fdopen(args.rep_fd, 'w', buffering=1)
        try:
            for line in commands:
                request = json.loads(line)
                try:
                    result = getattr(project, request['op'])(*request.get('args', ()), **request.get('fields', {}))
                    reply = dict(id=request['id'], ok=True, result=result)
                except Exception as exc:
                    reply = dict(id=request['id'], ok=False, error=f'{type(exc).__name__}: {redact(exc, root)}')
                replies.write(json.dumps(reply) + '\n')
                if request['op'] == 'close':
                    break
        finally:
            if project.thread is not None:  # close never came
                project.close()


def parse():
    parser = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    parser.add_argument('--alpha', default=OMP, help='provider of the calling actor (default omp)')
    parser.add_argument('--beta', default=PI, help='provider of the asked actor (default pi)')
    parser.add_argument('--actor', action='append', default=[], metavar='NAME=PROVIDER[:MODE]',
                        help='extra or replaced actor mapping of every project, repeatable')
    parser.add_argument('--modes', default='ondemand', choices=MODES, help='residency mode of every worker without its own (default ondemand)')
    parser.add_argument('--legacy-omp', action='store_true', help='OMP auto workers use the M5 CCB_OMP_WORKER=1 contract')
    parser.add_argument('--quick', action='store_true', help='only the --project refusal of the routing proofs')
    parser.add_argument('--projects', type=int, default=2, help='concurrent projects (at least two)')
    parser.add_argument('--idle', type=float, default=.65, help='idle seconds before a worker hibernates')
    parser.add_argument('--deadline', type=float, default=150., help='wait budget of each project in seconds')
    parser.add_argument('--root', help='existing directory for the unique temporary base directory')
    parser.add_argument('--keep', action='store_true', help='keep the temporary base directory')
    parser.add_argument('--child', help=argparse.SUPPRESS)  # internal: the project this process runs
    parser.add_argument('--project-root', help=argparse.SUPPRESS)  # internal
    parser.add_argument('--runtime', help=argparse.SUPPRESS)  # internal: the shared XDG_RUNTIME_DIR
    parser.add_argument('--cmd-fd', type=int, help=argparse.SUPPRESS)  # internal
    parser.add_argument('--rep-fd', type=int, help=argparse.SUPPRESS)  # internal
    parser.add_argument('--hold', action='store_true', help=argparse.SUPPRESS)  # internal: hold one host slot
    return parser.parse_args()


def main():
    args = parse()
    if args.hold:
        return hold()
    if args.child:
        return serve(args)
    if not isolated():
        raise SystemExit('requires isolated PID and network namespaces')
    if args.projects < 2:
        raise SystemExit('--projects must be at least two')
    if args.root and not Path(args.root).is_dir():
        raise SystemExit('--root must be an existing directory')
    host = Host(args)
    try:
        host.run()
    finally:
        if not args.keep:
            shutil.rmtree(host.base, ignore_errors=True)


if __name__ == '__main__':
    main()
