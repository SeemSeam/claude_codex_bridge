"""Opt-in Linux route smoke for the multi-provider residency rollout.

Run inside an isolated PID and network namespace, exactly like test/residency_smoke.py::

    unshare -Urnpf --mount-proc env -i PATH="$PATH" .venv/bin/python test/residency_route_smoke.py
    ... test/residency_route_smoke.py --actor gamma=pi       # another provider for the third actor
    ... test/residency_route_smoke.py --alpha pi --beta omp  # the other direction

Three OMP and Pi actors of test/residency_smoke.py: ``alpha`` (A, the caller), ``beta`` (B) and
``gamma`` (C). All rest before the first request. Every request below is the real ask CLI in the
synthetic project and every answer is the real CCBD dispatcher's; nothing addresses a supervisor
socket, a store or a worker. Model answers come from test/residency_loopback.py.

What the smoke proves when it passes, from the jobs, callback edges and replies CCBD recorded:

- A -> B -> C. A asks B. While B's own model request is held, the request thread runs the CLI in
  B's caller context: B's plain ask is refused, its ``ask --chain`` to the resting C is accepted
  and tied to B's running job, which the CLI reports as running. B's turn ends as a delegated
  parent that owes the caller no reply. CCBD keeps B awake for the pending callback while C
  runs; C's result continues B's original task in B's own session and one result reaches A.
- B -> A: the same route with the caller itself as the dependent child.
- One broadcast ask wakes two resting workers, and the reply of each job the CLI accepted is
  returned by ``ccb wait-all``.
- ``ask --chain`` from a resting actor is refused and leaves no job.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import threading
import time
import traceback
from pathlib import Path
import uuid

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / 'lib'))
sys.path.insert(0, str(REPO / 'test'))

from message_bureau import CallbackEdgeState  # noqa: E402
from residency_loopback import COMPLETIONS, REPLY  # noqa: E402
from mailbox_kernel import InboundEventType  # noqa: E402
from message_bureau.reply_payloads import reply_id_from_payload  # noqa: E402
from residency_smoke import BUILTIN, OMP, RESTING, Residency, main, redact, settings_of, tree  # noqa: E402

THIRD = 'gamma'  # C, the actor B delegates to; --actor gamma=PROVIDER[:MODE] replaces it
ANCHOR = 'CCB_REQ_ID:'  # what production puts before a dispatched task; a reply or a title request carries none
HOLD_S = 60.  # a held model request opens by itself after this, as the loopback's own gate does
TERMINAL = ('completed', 'incomplete', 'failed', 'cancelled')  # statuses a job's last row can no longer leave
SUBMITTED = re.compile(r'\[CCB_ASYNC_SUBMITTED jobs?=([^\]]*)\]')
FIELD = re.compile(r'^(\w+): ?(.*)$')


def fields(text):
    """The first ``key: value`` of every key in a CLI report."""
    found = {}
    for line in text.splitlines():
        match = FIELD.match(line)
        if match:
            found.setdefault(match.group(1), match.group(2))
    return found

def accepted(text):
    """What the CLI's submission line accepted: each target with its job.

    One target is reported as ``<job> target=<agent>``, a broadcast as ``<job>@<agent>`` for every target.
    """
    found = SUBMITTED.search(text)
    if found is None:
        return None
    jobs = {}
    for item in found.group(1).split(','):
        job, _, target = item.partition('@') if '@' in item else item.partition(' target=')
        jobs[target] = job
    return jobs


class Tasks:
    """Per-actor gates and a one-shot hook for dispatched tasks, run in the model request thread.

    The loopback answers through the handler registered for a wire format; an instance replaces
    the one OMP and Pi speak. A dispatched task, a request production anchored with
    ``CCB_REQ_ID``, first runs its actor's hook, then waits until the rig opens that actor's
    gate. Every other request, and the answering itself, stays the loopback's own.
    """

    def __init__(self, loop):
        self.loop, self.inner, self.errors = loop, loop.handlers[COMPLETIONS], []
        self.gates: dict[str, threading.Event] = {}
        self.holds: dict[str, int] = {}  # per actor, the requests that arrived while its gate was closed
        self.hooks: dict[str, object] = {}

    def install(self):
        with self.loop.lock:
            self.loop.handlers[COMPLETIONS] = self

    def hold(self, *actors):
        for actor in actors:
            self.gates.setdefault(actor, threading.Event()).clear()

    def release(self, *actors):
        for actor in actors or tuple(self.gates):
            self.gates[actor].set()

    def hook(self, actor, fn):
        self.hooks[actor] = fn

    def __call__(self, exchange):
        if exchange.task() and ANCHOR in exchange.turn:
            fn, self.hooks[exchange.actor] = self.hooks.get(exchange.actor), None
            try:
                if fn is not None:
                    fn()
                if exchange.actor in self.gates:
                    if not self.gates[exchange.actor].is_set():
                        self.holds[exchange.actor] = self.holds.get(exchange.actor, 0) + 1
                    self.gates[exchange.actor].wait(HOLD_S)
            except Exception as exc:
                self.errors.append(f'{type(exc).__name__}: {exc}')
                raise
        return self.inner(exchange)

    def answer(self, exchange, text):
        self.inner.answer(exchange, text)

    def check(self, root):
        """Fail the rig's wait once a hook failed; the text came from another thread, so it is redacted."""
        if self.errors:
            raise AssertionError('the model request hook failed: ' + redact(self.errors[0], root))


class Routes(Residency):
    """The residency rig with the actors A, B and C, routed only through the real CLI."""

    def __init__(self, root, loop, actors, **options):
        assert len(actors) in (2, 3), 'the route smoke runs exactly the actors A, B and C'
        actors = [*actors, *((settings_of(f'{THIRD}={OMP}', actors[1][2]),) if len(actors) == 2 else ())]
        assert all(provider in BUILTIN for _, provider, _ in actors), 'the route smoke runs OMP and Pi actors only'
        super().__init__(root, loop, actors, **options)
        self.a, self.b, self.c = self.names
        self.tasks, self.nested, self.cli_time = Tasks(loop), None, []
        self.owned = {n: [] for n in self.names}  # each actor's own earlier tasks, which its recovered session must still show
        self.records = {}  # each worker's hibernation record at its last proof: an untouched worker keeps it, a participant replaces it

    def wait(self, label, test, timeout=30):
        def guarded():
            self.tasks.check(self.root)
            return test()

        return super().wait(label, guarded, timeout)

    def sleep_proof(self, *touched):
        """Every worker rests. Each actor in ``touched`` took part since the last proof and must have written a new hibernation record for the same native session; every other actor must still hold the record it had then."""
        self.wait('resting ' + ','.join(self.worker_names), lambda: all(self.resting(n) for n in self.worker_names))
        assert set(touched) <= set(self.worker_names), 'a non-worker was named as having taken part'
        for n in self.worker_names:
            path = self.workers[n].path
            raw = path.read_bytes() if path.exists() else None
            if n in touched:
                assert raw is not None, f'{n} took part but wrote no hibernation record'
                saved = json.loads(raw)
                assert self.sessions.setdefault(n, saved['checkpoint']['session_id']) == saved['checkpoint']['session_id'], 'the native session changed'
                assert saved['previous'] not in self.seen, 'a participant reused a hibernation record'
                self.seen.add(saved['previous'])
            else:
                assert n not in self.records or raw == self.records[n], f'{n} did not take part but its hibernation record changed'
            self.records[n] = raw
            for _ in range(10):  # stable across samples: no stale wake races the record
                assert self.workers[n].summary['residency_state'] in RESTING
            assert self.residency_states(n) and self.residency_states(n) <= set(RESTING), 'the queue API disagrees'
            assert int(self.tmux('display-message', '-p', '-t', self.panes[n], '#{pane_pid}')) == self.owners[n]
            assert not self.children(n)
        return {n: tree(self.owners[n]) for n in self.worker_names}

    # -- the CLI ----------------------------------------------------------------------

    def cli(self, script, *args, actor=None):
        """One real CLI process in the synthetic project: ``(exit code, stdout, stderr)``, returned and never printed."""
        env = dict(os.environ, **({'CCB_CALLER_ACTOR': actor} if actor else {}))
        started = time.monotonic()
        try:
            done = subprocess.run([sys.executable, str(REPO / script), *args], cwd=self.root, env=env, stdin=subprocess.DEVNULL,
                                  capture_output=True, text=True, timeout=20)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise RuntimeError(f'{script} did not finish ({type(exc).__name__})') from None
        self.cli_time.append(time.monotonic() - started)
        return done.returncode, done.stdout, done.stderr

    def submit(self, target, token, *, actor=None, chain=False):
        """``ask [--chain] <target | all> -- token``: the job the CLI accepted for every target it named."""
        flags = ('--chain',) if chain else ()
        code, out, err = self.cli('bin/ask.py', *flags, target, '--', token, actor=actor or self.a)
        jobs = accepted(out) if code == 0 else None
        if jobs is None:
            raise RuntimeError(f'the ask CLI refused rc={code} stdout_bytes={len(out)} stderr_bytes={len(err)}')
        return jobs

    def refused(self, label, target, token, *, actor, chain=False):
        """An ask production must refuse: the CLI fails and no actor gains a job."""
        store = self.app.dispatcher._job_store
        before = [len(store.list_agent(n)) for n in self.names]
        flags = ('--chain',) if chain else ()
        code = self.cli('bin/ask.py', *flags, target, '--', token, actor=actor)[0]
        assert code != 0, 'the ask CLI accepted a request production must refuse'
        assert [len(store.list_agent(n)) for n in self.names] == before, 'a refused ask left a job behind'
        self.stage(label)

    def awaited(self, actor, job):
        """``ccb wait-all <job>``: the CLI returns the one completed reply of ``actor`` for that job."""
        code, out, _ = self.cli('ccb.py', 'wait-all', job, '--timeout', '20')
        report = fields(out)
        assert code == 0 and report.get('wait_status') == 'satisfied' and report.get('received_count') == '1', f'wait-all exited {code}'
        reply = report.get('reply', '')
        assert f'agent={actor} ' in reply and f'job={job} ' in reply and 'terminal=completed' in reply, 'the reply belongs to another job or actor'
        assert report.get('reply_text') == REPLY and out.count('reply_text: ') == 1, 'the reply text is not the model answer'

    # -- what CCBD recorded ---------------------------------------------------------------

    def jobs(self, agent):
        d = self.app.dispatcher
        return {j.job_id: d.get(j.job_id) for j in d._job_store.list_agent(agent)}

    def receipts(self):
        """The caller's jobs whose only task is delivering a reply."""
        from ccbd.services.dispatcher_runtime.reply_delivery import is_reply_delivery_job
        return [job for job in self.jobs(self.a).values() if is_reply_delivery_job(job)]

    def new_receipts(self, before):
        """The caller's reply delivery jobs created since ``before``."""
        return [job for job in self.receipts() if job.job_id not in before['receipt_ids']]

    def delivered(self, before, count, label):
        """Wait until ``count`` new receipts settled on the caller's side, then require exactly that many, each delivered."""

        def settled():
            fresh = self.new_receipts(before)
            return fresh if len(fresh) >= count and all(job.status.value in TERMINAL for job in fresh) else None

        fresh = self.wait(label, settled)
        assert len(fresh) == count, f'{len(fresh)} results reached the caller, expected {count}'
        bad = self.failure_codes(**{f'receipt{i}': job.job_id for i, job in enumerate(fresh)})
        assert not bad, bad

    def edges(self):
        return self.app.dispatcher._message_bureau._callback_edge_store.list_latest()

    def snapshot(self):
        """What the proofs compare later: requests, jobs, receipts and callback edges."""
        return dict(tasks={n: len(self.loop.history(n, 'task')) for n in self.names}, jobs={n: len(self.jobs(n)) for n in self.names},
                    caller=len(self.loop.history(self.a, 'caller')), receipt_ids=frozenset(job.job_id for job in self.receipts()), edges=len(self.edges()))

    def saw(self, actor, token, before):
        """The first request of ``actor`` after ``before`` that carried ``token``, once there is one."""
        return next((call for call in self.loop.history(actor, 'task')[before['tasks'][actor]:] if token in call.seen), None)

    def events(self, agent, kind, job):
        """Payloads of the ``kind`` events CCBD recorded for ``job`` under ``agent``."""
        return [event.payload for event in self.app.dispatcher._event_store.read_since(agent)[1] if event.type == kind and event.job_id == job]

    def waiting(self, agent):
        """CCBD refuses to hibernate the parent of a pending callback: resident, its native child alive, last refusal ``callback_pending``."""
        worker = self.workers[agent]
        return (worker.summary['residency_state'], worker.summary.get('residency_reason')) == ('resident', 'callback_pending') and bool(self.children(agent))

    def last_row(self, job):
        """A job's last row without identities: agent, status, delegated turn, suppressed reply."""
        record = self.app.dispatcher.get(job)
        decision = record.terminal_decision or {}
        return record.agent_name, record.status.value, bool(decision.get('delegated')), bool(decision.get('suppress_reply'))

    def mailbox_events(self):
        """The latest row of every inbound event of every actor."""
        inbox = self.app.dispatcher._message_bureau._inbound_store
        return list({event.inbound_event_id: event for n in self.names for event in inbox.list_agent(n)}.values())

    def chain_state(self, edge):
        """The chain as CCBD records it, redacted: edge state, the last rows of its three jobs and the reply count."""
        d, bureau = self.app.dispatcher, self.app.dispatcher._message_bureau
        latest = bureau.callback_edge(edge.edge_id) or edge
        cont = d.get(latest.continuation_job_id) if latest.continuation_job_id else None
        kind = () if cont is None else (cont.request.message_type, cont.request.from_actor)
        return redact(f"edge {latest.state.value} parent {self.last_row(latest.parent_job_id)} child {self.last_row(latest.child_job_id)} "
                      f"continuation {None if cont is None else self.last_row(cont.job_id) + kind} "
                      f"replies {len(bureau._reply_store.list_message(latest.parent_message_id))}", self.root)

    def failure_code(self, job):
        """Why a job ended badly, as bounded codes from its own metadata. Never a reply, a message or a path."""
        decision = self.app.dispatcher.get(job).terminal_decision or {}
        diagnostics = decision.get('diagnostics') or {}
        code = '/'.join(str(decision.get(key) or '-') for key in ('status', 'reason', 'confidence'))
        names = sorted(set(re.findall(r'\b[a-z]+(?:_[a-z0-9]+)+\b', str(diagnostics.get('error') or ''))))[:6]
        true = sorted(key for key, value in diagnostics.items() if value is True and re.fullmatch(r'[a-z_]{1,40}', key))
        shown = code if re.fullmatch(r'[a-z0-9_/.-]{1,64}', code) else f'<unlisted {len(code)}>'  # a bare code is shown as is; anything else only by its length
        return ' '.join(part for part in (shown, f"error={','.join(names)}" if names else '', f"true={','.join(true)}" if true else '') if part)[:200]

    def failure_codes(self, **jobs):
        """One ``FAILURE CODE`` report for every job whose last row is not completed; '' when every one completed."""
        bad = [f'{name} {self.failure_code(job)}' for name, job in jobs.items() if self.app.dispatcher.get(job).status.value != 'completed']
        return f'FAILURE CODE {"; ".join(bad)}' if bad else ''

    def rig_facts(self, actor, root, leaf, before):
        """Whether the rig itself could have caused a failure: loopback errors, gates that held a request, the tokens it carried."""
        call = self.saw(actor, leaf, before)
        tokens = 'unseen' if call is None else f"own token {root in call.markers}, child token {leaf in call.seen}, earlier tasks {set(self.owned[actor]) <= set(call.seen)}"
        return f"loopback {self.loop.counts()}, gate holds {self.tasks.holds}, continued request {tokens}"

    # -- the dependent child ----------------------------------------------------------------

    def dependent(self, child, token):
        """The hook, in B's request thread while B's task is held: B asks ``child`` through the CLI."""
        active = self.app.dispatcher._state.active_job(self.b)
        assert active, 'B has no running job to tie a chain to'
        self.refused('plain ask from the running B refused without a job', child, token, actor=self.b)
        self.nested = active, self.submit(child, token, actor=self.b, chain=True)[child]

    def chain(self, child):
        """A asks B; B's running turn delegates to ``child`` through the CLI and continues with the child's result."""
        a, b, loop, d, tasks = self.a, self.b, self.loop, self.app.dispatcher, self.tasks
        root, leaf = uuid.uuid4().hex, uuid.uuid4().hex
        loop.expect(b, root)
        loop.expect(child, leaf)
        before, self.nested = self.snapshot(), None
        tasks.hold(b, child)
        tasks.hook(b, lambda: self.dependent(child, leaf))
        parent = self.submit(b, root)[b]
        self.wait('B is running and its chain ask was accepted through the CLI', lambda: self.nested is not None)
        running, delegated = self.nested
        assert running == parent, 'the chain is tied to another job than the one that woke B'
        code, out, _ = self.cli('bin/ask.py', 'get', parent)
        assert code == 0 and fields(out).get('status') == 'running', "the CLI does not report B's job as running"
        edge, record = d._message_bureau.callback_edge_for_child_job(delegated), d.get(delegated)
        assert edge is not None, 'CCBD recorded no callback edge for the accepted chain'
        assert (edge.parent_job_id, edge.parent_agent, edge.callback_target_agent, edge.original_caller) == (parent, b, b, a), 'CCBD tied the child to another parent or caller'
        assert edge.state is CallbackEdgeState.PENDING, 'the child was accepted outside a pending chain'
        assert (record.agent_name, record.request.from_actor, record.request.route_options.get('mode')) == (child, b, 'chain'), "the accepted job is not B's chain to the child"
        first = self.saw(b, root, before)
        assert leaf not in first.seen and set(self.owned[b]) <= set(first.seen), "B's own request lost earlier tasks or already knew the child task"
        tasks.release(b)

        self.wait("B's own turn ended as a delegated parent", lambda: (d.get(parent).terminal_decision or {}).get('delegated'))
        assert not self.new_receipts(before), 'a delegated parent already answered the caller'
        self.wait("the child's request is held and B waits awake for it", lambda: self.saw(child, leaf, before) and self.waiting(b))
        call = self.saw(child, leaf, before)
        assert leaf in call.markers and set(self.owned[child]) <= set(call.seen), "the child's request is not its own task on its recovered session"
        assert self.workers[b].summary['residency_state'] == 'resident' and self.children(b), 'the parent is not awake in its own session while its child runs'
        assert d.get(delegated).status.value == 'running', 'the woken child did not claim its task'
        edge = d._message_bureau.callback_edge(edge.edge_id)
        assert edge.state is CallbackEdgeState.PENDING and edge.continuation_job_id is None, 'B was continued before its child answered'
        tasks.release(child)

        def settled():
            """The continuation's last row is terminal, its reply is recorded and the edge is closed; else None."""
            latest = d._message_bureau.callback_edge(edge.edge_id)
            cont = d.get(latest.continuation_job_id) if latest.continuation_job_id else None
            closed = latest.state is CallbackEdgeState.DONE and bool(d._message_bureau._reply_store.list_message(latest.parent_message_id))
            return (latest, cont) if closed and cont is not None and cont.status.value in TERMINAL else None

        try:
            edge, cont = self.wait('the continuation finished, its reply was recorded and the chain closed', settled)
        except TimeoutError:
            self.stage(f'{self.chain_state(edge)}; {self.rig_facts(b, root, leaf, before)}')
            raise
        options = cont.request.route_options
        state = self.chain_state(edge)
        self.stage(state)
        bad = self.failure_codes(parent=parent, child=delegated, continuation=cont.job_id)
        if bad:
            self.stage(f'{bad}; {self.rig_facts(b, root, leaf, before)}')
        created, = self.events(child, 'callback_edge_created', delegated)
        assert (created['parent_job_id'], created['callback_target_agent'], created['original_caller']) == (parent, b, a), "CCBD's own record ties the child to another parent or caller"
        handed, = self.events(b, 'job_delegated_chain', parent)
        assert (handed['edge_id'], handed['chain_child_job_id'], handed['chain_target_agent']) == (edge.edge_id, delegated, b), "CCBD's own record delegates B's turn elsewhere"
        admitted, = self.events(b, 'job_accepted', cont.job_id) + self.events(b, 'job_queued', cont.job_id)
        assert admitted.get('chain_continuation') is True, 'the continuation was not admitted as the chain continuation'
        assert edge.original_task_id == edge.parent_message_id, 'the chain lost the original task'
        provenance = cont.request.from_actor, cont.request.to_agent, cont.request.reply_to, cont.request.task_id
        assert provenance == (a, b, edge.parent_message_id, edge.original_task_id), 'the continuation lost the original caller, task or message'
        assert (cont.agent_name, cont.status.value, cont.request.message_type) == (b, 'completed', 'chain_continuation'), f"the continuation is not B's answer: {state}"
        assert (options.get('chain_edge_id'), options.get('chain_parent_job_id'), options.get('chain_child_job_id')) == (edge.edge_id, parent, delegated), 'the continuation is tied to another chain'
        assert edge.child_status == 'completed' and edge.child_reply_id, "the child's result did not reach the chain"
        assert self.last_row(parent)[2:] == (True, True), f"B's own turn is not a delegated, reply-less row: {self.last_row(parent)}"
        assert set(self.owned[b] + [root]) <= set(self.saw(b, leaf, before).seen), "B's continued request lost its original task or earlier tasks"
        self.delivered(before, 1, 'one result delivered to the caller')
        assert len(self.jobs(b)) == before['jobs'][b] + 2, 'B ran jobs other than its own task and the continuation'
        assert len(self.jobs(child)) == before['jobs'][child] + 1 + (child == a), 'the child ran its task more than once'
        replies = d._message_bureau._reply_store.list_message(edge.parent_message_id)
        # The child's reply belongs to the chain alone: recorded, published to no mailbox. One reply of the parent message reaches the caller.
        events = self.mailbox_events()
        assert not [event for event in events if reply_id_from_payload(event.payload_ref) == edge.child_reply_id], f"the child's reply reached a mailbox; {state}"
        deliveries = [event for event in events if event.event_type is InboundEventType.TASK_REPLY and event.message_id == edge.parent_message_id]
        answered = len(replies) == 1 and (replies[0].agent_name, replies[0].terminal_status.value) == (b, 'completed') and REPLY in replies[0].reply
        assert answered and len(deliveries) == 1 and reply_id_from_payload(deliveries[0].payload_ref) == replies[0].reply_id, f"the caller was not answered exactly once by B's final result: delivered {len(deliveries)}; {state}"
        assert len(self.edges()) == before['edges'] + 1, 'the route left more than one callback edge'
        self.awaited(child, delegated)
        self.awaited(b, edge.continuation_job_id)
        self.sleep_proof(a, b, child)
        self.owned[b].append(root)
        self.owned[child].append(leaf)
        self.stage(f'chain {a}->{b}->{child}: dependent child, delegated parent kept awake, continuation in the parent session, one result')

    def broadcast(self):
        """One ``ask all`` from the caller: both other resting workers wake, answer and report through the CLI."""
        loop, d, tasks = self.loop, self.app.dispatcher, self.tasks
        others = [n for n in self.worker_names if n != self.a]
        assert len(others) == 2 and all(self.resting(n) for n in self.worker_names), 'the broadcast needs two resting workers beside the caller'
        token = uuid.uuid4().hex
        for n in others:
            loop.expect(n, token)
        before = self.snapshot()
        tasks.hold(*others)
        jobs = self.submit('all', token)
        assert sorted(jobs) == sorted(others), 'the broadcast did not name exactly the two other actors'
        for n in others:
            self.wait(f'{n} woken by the broadcast', lambda n=n: self.saw(n, token, before))
            call = self.saw(n, token, before)
            assert token in call.markers and set(self.owned[n]) <= set(call.seen), 'the broadcast request lost the earlier tasks of its actor'
            assert d.get(jobs[n]).status.value == 'running' and self.workers[n].summary['residency_state'] == 'resident', 'the woken worker is not running its job'
        tasks.release(*others)

        def settled():
            rows = [d.get(jobs[n]) for n in others]
            return rows if all(row.status.value in TERMINAL for row in rows) else None

        rows = self.wait('both broadcast tasks settled', settled)
        bad = self.failure_codes(**{f'task{i}': row.job_id for i, row in enumerate(rows)})
        assert not bad, bad
        assert len({d.get(jobs[n]).submission_id for n in others}) == 1, 'the broadcast was not one submission'
        self.delivered(before, 2, 'two results delivered to the caller')
        assert len(loop.history(self.a, 'caller')) >= before['caller'] + 2, 'the caller model was not asked for both results'
        for n in others:
            self.awaited(n, jobs[n])
            self.owned[n].append(token)
        self.sleep_proof(*self.names)
        self.stage(f'broadcast {self.a}->{"+".join(others)}: two resting workers woken, two replies returned through the CLI')

    # -- orchestration ----------------------------------------------------------------------

    def run(self, quick=False):
        os.environ.update(CCB_TMUX_SOCKET_PATH=self.sock, CCB_CCBD_IDLE_FULL_HEARTBEAT_INTERVAL_S='0.1',
                          CCB_TEST_ROOTS=str(self.root), CCB_SOURCE_ALLOWED_ROOTS=str(self.root))
        self.write_config()
        from project_command_trust import approve_project_commands
        approve_project_commands(self.root)
        self.tasks.install()
        try:
            self.mount()
            self.sleep_proof()
            self.refused('chain ask from the resting B refused without a job', self.c, uuid.uuid4().hex, actor=self.b, chain=True)
            self.chain(self.c)
            self.chain(self.a)
            self.broadcast()
            print('routes: chains 2, callback edges', len(self.edges()), 'jobs', {n: len(self.jobs(n)) for n in self.names},
                  'task requests', {n: len(self.loop.history(n, 'task')) for n in self.names},
                  'caller turns', len(self.loop.history(self.a, 'caller')), 'CLI calls', len(self.cli_time),
                  'CLI s', round(sum(self.cli_time), 1), flush=True)
        finally:
            self.tasks.release()
            try:
                self.unmount()
            finally:
                if self.panes:
                    subprocess.run(['tmux', '-S', self.sock, 'kill-server'], capture_output=True, timeout=3)


if __name__ == '__main__':
    try:
        main(Routes)
    except Exception as exc:  # the report stays free of identities, tokens and paths
        frame = traceback.extract_tb(exc.__traceback__)[-1]
        print('FAILED', type(exc).__name__, redact(exc, REPO), f'at {Path(frame.filename).name}:{frame.lineno}', flush=True)
        raise SystemExit(1) from None
