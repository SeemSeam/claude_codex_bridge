"""Opt-in Linux residency stress and latency/memory benchmark of the Pi RPC worker.

Run inside an isolated PID and network namespace, exactly like test/omp_worker_smoke.py::

    unshare -Urnpf --mount-proc env -i PATH="$PATH" .venv/bin/python test/residency_stress.py
    ... test/residency_stress.py --cold 1 --restarts 0 --reads 5 --mailbox 0   # one supervised cycle: the fastest subset
    ... test/residency_stress.py --mailbox 0                  # supervised lifecycle only, seconds
    ... test/residency_stress.py --cold 30 --mailbox 40       # 100 task cycles, once for acceptance
    ... test/residency_stress.py --cold 0 --restarts 0 --mailbox 3   # one cold/warm pair, then a final unpaired cold task

Nothing is synthesized. Every task is one prompt to a real ``pi --mode rpc`` child whose model
is the loopback server of test/residency_loopback.py, and every number comes from the kernel
(``/proc`` identities and PSS) or from timestamps taken here. Three measurements, smallest first.

Supervised lifecycle (``--cold``, ``--warm``): the launcher's worker command
``python -I supervisor.py <lease> <signature> '<options>'`` runs as a child of this process with
the real Pi driver and a lease naming this process as its daemon. One cold cycle is the control
protocol the daemon itself speaks: status, wake, status until the restored child is verified
against its checkpoint, publish, submit, poll, ack, sleep, status. Warm tasks then run on the
instance the cold cycle opened. While no child exists, ``--reads`` status reads must leave the
worker asleep, and after every sleep each native ``(ppid, starttime)`` must be gone.

Same-session restart (``--restarts``): the Pi driver alone reopens the final checkpoint through a
byte-identical copy of the session file, so a cold wake is compared with a plain restart of the
very same native session.

Mailbox (``--mailbox``): the project of test/residency_smoke.py with its real launcher, CCBD
daemon and ask CLI. Tasks come in pairs: a cold task wakes the hibernated worker and the next
one must run on the instance it left resident, which is then watched to its rest with every
native process gone; an odd final task is an unpaired cold one. A task meant to find the worker
resident that finds it hibernated is a missed warm sample, reported as such and counted as cold.
CCBD's acceptance of a task is timed apart from the verified readiness of its worker, and only
observed moments are timed: a sample the watcher missed is counted, never dated by another.
"""
from __future__ import annotations

import argparse
from datetime import datetime
import hashlib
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
import traceback
import uuid

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / 'lib'))
sys.path.insert(0, str(REPO / 'test'))

from provider_backends.residency import pi, supervisor, transport  # noqa: E402
from residency_loopback import COMPLETIONS, REPLY, Loopback  # noqa: E402
from residency_smoke import OMP, PI, Residency, natives, redact, settings_of, tree  # noqa: E402

SOLO = 'solo'  # the actor of the standalone supervisor
POLL_S = .005
END = float('inf')  # monotonic deadline of the whole run
VERBOSE = False


def isolated() -> bool:
    """PID 1 of a namespace whose only interface is loopback.

    ``/sys/class/net`` shows the interfaces of whoever mounted sysfs, so a namespace entered
    without a new sysfs mount still lists the host's there; the procfs ``--mount-proc`` mounts
    belongs to the namespace.
    """
    if os.getpid() != 1:
        return False
    try:
        lines = Path('/proc/net/dev').read_text().splitlines()[2:]
    except OSError:
        return False
    return {line.split(':')[0].strip() for line in lines} == {'lo'}


def until(label, test, timeout):
    """Poll ``test`` every few milliseconds until it returns a value, never past the run's budget."""
    end = min(time.monotonic() + timeout, END)
    while True:
        value = test()
        if value:
            return value
        if time.monotonic() >= end:
            raise TimeoutError(label)
        time.sleep(POLL_S)


def spread(values):
    """Count, p50, p95 and max of a sample of seconds, in milliseconds; an empty sample reports its count only."""
    ordered = sorted(values)  # the sample may be a generator: materialized once, before any length is taken
    if not ordered:
        return dict(n=0)

    def at(fraction):
        position = (len(ordered) - 1) * fraction
        low = int(position)
        return ordered[low] + (ordered[min(low + 1, len(ordered) - 1)] - ordered[low]) * (position - low)

    return dict(n=len(ordered), p50=round(at(.5) * 1000, 1), p95=round(at(.95) * 1000, 1), max=round(ordered[-1] * 1000, 1))


def kib(values):
    """Median PSS and SwapPss of process trees, in KiB; an empty sample reports its count only."""
    values = tuple(values)  # the sample may be a generator: materialized once, before any length is taken
    if not values:
        return dict(n=0)
    return dict(n=len(values), pss=round(statistics.median([value[0] for value in values])),
                swap=round(statistics.median([value[1] for value in values])))


def paired(index, cycles) -> bool:
    """True when the next task is planned to run on the instance this one leaves resident: an even task that is not the
    last. No rest is awaited after it; the odd task that follows, or a final unpaired cold one, is watched to the rest."""
    return index % 2 == 0 and index + 1 < cycles


def task_job(records, token) -> set[str]:
    """Ids of the jobs whose request carries a task. CCBD appends a row for every status change, so a task's jobs are
    counted by unique id, never by rows."""
    return {record.job_id for record in records if record.request.body == token}


def natives_below(pid) -> dict[int, int]:
    """Kernel start time of every live process below ``pid``, by integer pid: the daemon names a verified native by
    its integer pid, and the smoke's ``natives`` reads the pids below a pane as text."""
    return {int(child): start for child, start in natives(pid).items()}


def measure(rows, ops):
    """The mailbox measurement of finished tasks, every figure taken from the rows that measured it: a cold task woke
    the worker, a warm one ran on the instance an earlier task left resident, and only a task after which nothing
    reuses that instance has a rest, a residual memory and a hibernation."""
    cold = [row for row in rows if row['woke']]
    warm = [row for row in rows if not row['woke']]
    keys = ('accepted', 'verified', 'model', 'settled', 'receipt')

    def took(group, key):
        return spread(row[key] for row in group if key in row)

    reductions = [1 - row['residual'][0] / row['peak'][0] for row in rows if 'residual' in row and row['peak']]
    wakes = sum(operation == 'wake' and ok for operation, _, ok in ops)
    sleeps = sum(operation == 'sleep' and ok for operation, _, ok in ops)
    assert wakes == sleeps == len(cold), 'a hibernated worker was not woken and put to sleep exactly once per cold task'
    return dict(
        tasks=len(rows), cold_tasks=len(cold), warm_tasks=len(warm), warm_missed=sum(row['missed'] for row in rows),
        verified_missed=sum('verified' not in row for row in rows),  # no readiness was seen to time: never another mark's time
        cold_ms={**{key: took(cold, key) for key in keys}, 'rest': took(cold, 'rest')},
        warm_ms={key: took(warm, key) for key in keys},
        hibernate_ms=took(rows, 'hibernate'),
        daemon_ms={operation: spread(latency for name, latency, ok in ops if name == operation and ok)
                   for operation in sorted({name for name, _, _ in ops})},
        daemon_refused=sum(not ok for _, _, ok in ops), daemon_wakes=wakes, daemon_sleeps=sleeps,
        pss_kib=dict(peak=kib(row['peak'] for row in rows if row['peak']), resident=kib(row['idle'] for row in rows if 'idle' in row),
                     residual=kib(row['residual'] for row in rows if 'residual' in row)),
        reduction_pct=round(statistics.median(reductions) * 100, 2) if reductions else None,
    )


def family(pid):
    """Kernel identity ``(ppid, starttime)`` of a process and of every live process below it."""
    found, pending = {}, [pid]
    while pending:
        current = pending.pop()
        try:
            found[current] = transport.process(current)
        except ProcessLookupError:
            continue  # it exited while being sampled
        pending.extend(child for child in transport.children(current) if child not in found)
    return found


def reused(pid, identity) -> bool:
    """True once no process has this identity any more: the pid is gone, a zombie, or belongs to a younger process."""
    try:
        return transport.process(pid) != identity
    except ProcessLookupError:
        return True


def note(label):
    if VERBOSE:
        print(round(time.monotonic(), 2), label, flush=True)


class Counter(Loopback):
    """The smoke's loopback, also keeping which task tokens a provider put in the final user turn of a request.

    ``Loopback.record`` classes every request carrying a registered token anywhere as a task, so
    a provider asking its model again on its own (a title, a summary) with the conversation along
    counts as one too. Only a request whose final user turn carries the token is a delivered task:
    a second such request for one token is a replay, none is a loss.
    """

    def __init__(self):
        super().__init__()
        self.turns: dict[str, dict[str, list[float]]] = {}  # actor -> token -> request times

    def record(self, exchange) -> str:
        kind = super().record(exchange)
        if kind == 'task':
            with self.lock:
                for token in (token for token, actors in self.expected.items() if exchange.actor in actors and token in exchange.turn):
                    self.turns.setdefault(exchange.actor, {}).setdefault(token, []).append(time.monotonic())
        return kind

    def deliveries(self, actor, token) -> list[float]:
        return self.turns.get(actor, {}).get(token, [])


class Sampler:
    """Peak PSS and SwapPss of one process tree, read every few milliseconds while a task runs."""

    def __init__(self, pid):
        self.pid, self.peak, self.samples, self.stop = pid, (0, 0), 0, threading.Event()
        self.thread = threading.Thread(target=self.run, daemon=True)

    def start(self):
        self.thread.start()
        return self

    def run(self):
        while not self.stop.is_set():
            try:
                found = tree(self.pid)
            except (FileNotFoundError, ProcessLookupError):
                found = None  # a member exited while being read
            if found:
                self.samples += 1
                self.peak = max(self.peak[0], found[0]), max(self.peak[1], found[1])
            self.stop.wait(.004)

    def finish(self):
        self.stop.set()
        self.thread.join(5)
        assert not self.thread.is_alive()
        return self.peak if self.samples else None


class Supervised:
    """The launcher's worker command on its own: the real supervisor, a real lease and a real Pi child.

    This process is the daemon the lease names, so the control socket accepts exactly the requests
    made here and nothing else ever talks to the worker. The Pi home holds only the loopback model,
    as under a launcher-prepared home in the smoke.
    """

    def __init__(self, root, loop, *, warm, reads):
        self.loop, self.warm, self.reads = loop, warm, reads
        self.dir = root / 'supervised'
        state = self.dir / 'state'
        self.home = state / 'home'
        for path in (self.home, state / 'sessions', state / 'residency'):
            path.mkdir(mode=0o700, parents=True)
            path.chmod(0o700)  # the supervisor refuses a socket directory others could write
        model = dict(id='fixture', name='Fixture', reasoning=False, input=['text'],
                     cost=dict(input=0, output=0, cacheRead=0, cacheWrite=0), contextWindow=32768, maxTokens=512)
        provider = dict(baseUrl=loop.url(SOLO) + '/v1', apiKey='local', api=COMPLETIONS, models=[model])
        (self.home / 'models.json').write_text(json.dumps(dict(providers=dict(loopback=provider))))
        self.lease, self.socket, self.guard = self.dir / 'lease.json', state / 'residency' / 'worker.sock', state / supervisor.GUARD_NAME
        if len(os.fsencode(self.socket)) >= 108:
            raise SystemExit('the temporary root leaves no room for a Unix socket: pass --root with a short path')
        self.project = 'stress-' + uuid.uuid4().hex[:12]
        self.lease.write_text(json.dumps(dict(ccbd_pid=os.getpid(), generation=1, mount_state='mounted', project_id=self.project)))
        self.opts = dict(provider=PI, actor=SOLO, cwd=str(self.dir), home=str(self.home), state_dir=str(state),
                         argv=[PI, '--provider', 'loopback', '--model', 'fixture'], socket=str(self.socket),
                         launch=uuid.uuid4().hex, mode='ondemand', project_id=self.project)
        self.raw = json.dumps(self.opts, sort_keys=True, separators=(',', ':'))
        supervisor.options(self.raw)  # the launch options, validated as the launcher does
        pi.validate(self.opts['argv'])
        self.signature = hashlib.sha256(self.raw.encode()).hexdigest()
        self.tokens: list[str] = []
        self.native: dict[int, tuple[int, int]] = {}
        self.proc = self.pid = self.identity = None

    def env(self):
        """The launcher's private environment in its smallest form: the worker's home is HOME, no version check, no telemetry."""
        return dict(os.environ, HOME=str(self.home), PI_SKIP_VERSION_CHECK='1', PI_TELEMETRY='0')

    def call(self, operation, **fields):
        request = dict(operation=operation, signature=self.signature, actor=SOLO, launch=self.opts['launch'], cwd=self.opts['cwd'],
                       generation=1, project_id=self.project, **fields)
        return transport.call(self.socket, request, 45 if operation == 'sleep' else 20)

    def status(self, phase=None):
        status = self.call('status')
        assert phase is None or status['phase'] == phase, f'supervisor is {status["phase"]}, expected {phase} {status["detail"]}'
        return status

    def reason(self):
        """The supervisor's own reason code from its log and nothing else from it."""
        codes = re.findall(r'residency supervisor: ([a-z0-9_:.]+)', (self.dir / 'supervisor.log').read_text(errors='replace'))
        return codes[-1] if codes else ''

    # -- lifecycle ---------------------------------------------------------

    def start(self):
        started = time.monotonic()
        with (self.dir / 'supervisor.log').open('ab') as log:
            self.proc = subprocess.Popen(
                [os.path.realpath(sys.executable), '-I', Path(supervisor.__file__).resolve(), str(self.lease), self.signature, self.raw],
                cwd=self.dir, env=self.env(), stdin=subprocess.DEVNULL, stdout=log, stderr=log)
        self.pid = self.proc.pid
        self.identity = transport.process(self.pid)

        def answering():
            if self.proc.poll() is not None:
                raise RuntimeError(f'supervisor exited rc={self.proc.returncode} {self.reason()}')
            try:
                return self.status()
            except (ConnectionError, OSError, ValueError):
                return None  # not listening yet

        status = until('supervisor status', answering, 30)
        return status, round((time.monotonic() - started) * 1000, 1)

    def stop(self):
        """End the supervisor. It has no child by now, and nothing it started may remain."""
        if self.proc is None:
            return
        self.proc.terminate()
        try:
            self.proc.wait(20)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait(5)
            raise RuntimeError('the supervisor ignored SIGTERM')
        assert reused(self.pid, self.identity), 'the supervisor outlived its stop'
        assert all(reused(pid, identity) for pid, identity in self.native.items()), 'a native process outlived the supervisor'

    # -- one cycle ---------------------------------------------------------

    def asleep(self, index):
        """``--reads`` status reads while no child exists: each answers at once and none wakes the worker."""
        first = self.status('cold' if index == 0 else 'hibernated')
        guard = self.guard.read_bytes() if self.guard.exists() else None
        requests = len(self.loop.history(SOLO))
        latencies = []
        for _ in range(self.reads):
            started = time.monotonic()
            later = self.status(first['phase'])
            latencies.append(time.monotonic() - started)
            assert later['child'] is None and later['checkpoint'] == first['checkpoint'], 'a status read changed the resting worker'
        assert (self.guard.read_bytes() if self.guard.exists() else None) == guard, 'a status read changed the guard'
        assert len(self.loop.history(SOLO)) == requests, 'a status read reached the model'
        assert set(family(self.pid)) <= {self.pid}, 'a status read started a child'
        return first, latencies

    def wake(self, checkpoint):
        """Wake and wait for the child. Accepted once the supervisor took the request; verified once the restored
        session is the checkpointed one, idle and a direct child of the supervisor."""
        started = time.monotonic()
        assert self.call('wake', checkpoint=checkpoint)['phase'] == 'waking', 'wake not accepted'
        marks = dict(accepted=time.monotonic() - started)

        def opened():
            try:
                status = self.call('status')
            except (ConnectionError, OSError):
                return None  # the child is being replaced; only a later answer counts
            if status['child'] is None and status['phase'] != 'waking':
                raise RuntimeError(f'wake failed {status["detail"]}')
            return status if status['child'] is not None else None

        status = until('native child', opened, 90)
        marks['child'] = time.monotonic() - started
        probe = status['probe']
        assert transport.process(status['child']) == (self.pid, status['born']), 'the child is not the supervisor\'s own'
        assert probe['pid'] == status['child'] and probe['idle'] is True, f'native child not idle: {probe["reason"]}'
        if checkpoint is not None:
            assert (probe['session_id'], probe['revision']) == (checkpoint['session_id'], checkpoint['revision']), (
                'the woken session is not the checkpointed one')
        marks['verified'] = time.monotonic() - started
        self.call('publish', checkpoint=status['checkpoint'], pid=status['child'])
        return self.status('resident'), marks

    def task(self, resident, delivery):
        """One prompt through the supervisor: submitted to the verified instance, completed by the native session and
        acknowledged once. The model must have been asked exactly once, with every earlier task still in its context."""
        loop, probe = self.loop, resident['probe']
        token = uuid.uuid4().hex
        loop.expect(SOLO, token)
        ids = dict(delivery_id=delivery, runtime_instance_id=probe['runtime_instance_id'], session_id=probe['session_id'])
        peak = Sampler(self.pid).start()
        started = time.monotonic()

        def accepted():
            try:
                return self.call('submit', body=token, reply=True, **ids)
            except transport.Refused as exc:
                if exc.reason not in ('not_ready', 'transition_denied'):
                    raise
                return None  # the native session is still settling

        def settled():
            result = self.call('poll', **ids)
            return result if result['state'] != 'running' else None

        try:
            answer = until('task accepted', accepted, 15)
            assert answer['state'] == 'running' and answer['session_id'] == probe['session_id'], f'task not accepted: {answer["state"]}'
            submitted = time.monotonic() - started
            result = until('task settled', settled, 90)
        finally:
            peak.stop.set()
        peak = peak.finish()
        elapsed = time.monotonic() - started
        assert result['state'] == 'completed' and REPLY in result['text'], f'task {result["state"]} {result.get("error", "")}'
        assert self.call('ack', **ids)['state'] == 'acked', 'task not acknowledged'
        deliveries = loop.deliveries(SOLO, token)
        assert len(deliveries) == 1, f'{len(deliveries)} native requests carried the task: replay or loss'
        context = [call for call in loop.history(SOLO, 'task') if token in call.seen]
        assert any(all(seen in call.seen for seen in (*self.tokens, token)) for call in context), 'an earlier task left the model context'
        self.tokens.append(token)
        return dict(submit=submitted, model=deliveries[0] - started, task=elapsed, peak=peak)

    def sleep(self):
        """Hibernate the idle instance: a cooperative close, then the same checkpoint held without a child."""
        def durable():
            status = self.status('resident')
            checkpoint, probe = status['checkpoint'], status['probe']
            if checkpoint is None or probe['idle'] is not True or checkpoint['revision'] != probe['revision']:
                return None  # the transcript is still being written
            return status

        status = until('durable checkpoint', durable, 30)
        started = time.monotonic()
        answer = self.call('sleep', before=status['probe'], born=status['born'], checkpoint=status['checkpoint'])
        assert answer['phase'] == 'hibernated' and answer['checkpoint'] == status['checkpoint'], 'sleep not confirmed'
        assert answer['detail'] == '', f'processes were left behind: {answer["detail"]}'
        return time.monotonic() - started, status['checkpoint']

    def cycle(self, index):
        """One cold cycle around a real Pi process: wake, a cold task, ``--warm`` tasks on the same instance, sleep."""
        row = dict(index=index)
        row['rest'], row['reads'] = self.asleep(index)
        assert transport.process(self.pid) == self.identity, 'the supervisor was replaced'
        row['residual'] = tree(self.pid)
        row['resident'], row['wake'] = self.wake(row['rest']['checkpoint'])
        native = family(self.pid)
        native.pop(self.pid, None)
        assert all(ppid == self.pid or ppid in native for ppid, _ in native.values()), 'a native process is not below the supervisor'
        self.native.update(native)
        started = time.monotonic()
        self.status('resident')
        row['status_live'] = time.monotonic() - started
        row['cold'] = self.task(row['resident'], f'cold-{index}')
        row['warm'] = [self.task(row['resident'], f'warm-{index}-{count}') for count in range(self.warm)]
        row['idle'] = tree(self.pid)
        row['sleep'], row['checkpoint'] = self.sleep()
        after = self.status('hibernated')
        assert after['child'] is None and after['checkpoint'] == row['checkpoint'], 'the sleeping worker changed'
        assert all(reused(pid, identity) for pid, identity in native.items()) and set(family(self.pid)) <= {self.pid}, (
            'a native process outlived hibernation')
        note(f'supervised cycle {index}: wake, {1 + self.warm} task(s), sleep')
        return row

    def restart(self, checkpoint, index):
        """The Pi driver alone reopens the final checkpoint through a byte-identical copy of the session file."""
        sessions = self.dir / f'restart-{index}' / 'sessions'
        sessions.mkdir(mode=0o700, parents=True)
        source = Path(checkpoint['session_path'])
        copy = sessions / source.name
        shutil.copyfile(source, copy)
        target = dict(checkpoint, session_path=str(copy))
        driver = pi.Driver(dict({key: self.opts[key] for key in supervisor.DRIVER_KEYS}, state_dir=str(sessions.parent), env=self.env()))
        child, identity = None, None
        try:
            started = time.monotonic()
            driver.open(target)  # refused unless this is exactly the checkpointed session and revision
            probe = driver.probe()
            ready = time.monotonic() - started
            assert probe['idle'] is True and (probe['session_id'], probe['revision']) == (target['session_id'], target['revision']), (
                'the restart is not the same native session')
            child, identity = probe['pid'], transport.process(probe['pid'])
            assert identity[0] == os.getpid(), 'the restarted Pi is not a child of this process'
            resident = tree(child)
            token = uuid.uuid4().hex
            self.loop.expect(SOLO, token)
            started = time.monotonic()
            assert REPLY in driver.run(token, delivery_id=f'restart-{index}', reply=False), 'the restarted session did not answer'
            task = time.monotonic() - started
            assert len(self.loop.deliveries(SOLO, token)) == 1, 'the restart was not delivered exactly once'
            self.tokens.append(token)
            driver.close()  # cooperative: stdin closed, the exit waited for
        except BaseException:
            driver.destroy()
            raise
        assert reused(child, identity), 'the restarted Pi outlived its close'
        return dict(ready=ready, task=task, resident=resident)

    # -- measurement -------------------------------------------------------

    def run(self, cycles, restarts):
        row = dict(layer='supervised', provider=PI)
        try:
            _, row['start_ms'] = self.start()
            rows = [self.cycle(index) for index in range(cycles)]
            repeated = [self.restart(rows[-1]['checkpoint'], index) for index in range(restarts)]
        finally:
            self.stop()
        cold = [cycle['cold'] for cycle in rows]
        warm = [task for cycle in rows for task in cycle['warm']]
        reductions = [1 - cycle['residual'][0] / task['peak'][0] for cycle in rows for task in (cycle['cold'], *cycle['warm']) if task['peak']]
        row.update(
            cold_cycles=len(rows), warm_tasks=len(warm), delivered=len(cold) + len(warm),
            followup_requests=len(self.loop.history(SOLO, 'task')) - len(self.tokens),
            wake_ms={key: spread(cycle['wake'][key] for cycle in rows) for key in ('accepted', 'child', 'verified')},
            cold_ms={key: spread(task[key] for task in cold) for key in ('submit', 'model', 'task')},
            warm_ms={key: spread(task[key] for task in warm) for key in ('submit', 'model', 'task')},
            sleep_ms=spread(cycle['sleep'] for cycle in rows),
            status_ms=dict(rest=spread(read for cycle in rows for read in cycle['reads']), live=spread(cycle['status_live'] for cycle in rows)),
            no_wake_reads=sum(len(cycle['reads']) for cycle in rows),
            pss_kib=dict(peak=kib(task['peak'] for task in (*cold, *warm) if task['peak']), resident=kib(cycle['idle'] for cycle in rows),
                         residual=kib(cycle['residual'] for cycle in rows)),
            reduction_pct=round(statistics.median(reductions) * 100, 2) if reductions else None,
            native=dict(seen=len(self.native), gone=sum(reused(pid, identity) for pid, identity in self.native.items())),
            supervisor_restarts=0, restart_tasks=len(repeated),
            restart_ms=dict(ready=spread(item['ready'] for item in repeated), task=spread(item['task'] for item in repeated)),
            restart_pss_kib=kib(item['resident'] for item in repeated),
        )
        row['loopback'] = self.loop.counts()
        return row


class Mailbox(Residency):
    """The smoke's project, driven by tasks in cold/warm pairs on one hibernating worker."""

    def stage(self, label):
        note(label)

    def time_daemon(self, managed):
        """Time every control request the daemon's own slot sends to the worker; the returned function restores it."""
        real = managed.Binding.call

        def timed(binding, operation, *args, **fields):
            started = time.monotonic()
            try:
                answer = real(binding, operation, *args, **fields)
            except Exception:
                self.ops.append((operation, time.monotonic() - started, False))
                raise
            self.ops.append((operation, time.monotonic() - started, True))
            return answer

        managed.Binding.call = timed
        return lambda: setattr(managed.Binding, 'call', real)

    def receipts(self, job_id):
        """The reply records of one task job and the unique ids of the caller's receipt jobs carrying them, from CCBD's
        own records: the job's attempt, the replies of that attempt and the caller's reply deliveries naming them."""
        from ccbd.services.dispatcher_runtime.reply_delivery_runtime.common import is_reply_delivery_job, reply_delivery_reply_id
        dispatcher = self.app.dispatcher
        control = dispatcher._message_bureau_control
        attempt = control._attempt_store.get_latest_by_job_id(job_id)
        replies = [] if attempt is None else [reply for reply in control._reply_store.list_message(attempt.message_id)
                                              if reply.attempt_id == attempt.attempt_id]
        ids = {reply.reply_id for reply in replies}
        return replies, {record.job_id for record in dispatcher._job_store.list_agent(self.caller)
                         if is_reply_delivery_job(record) and reply_delivery_reply_id(record) in ids}

    def received(self, job_id) -> bool:
        """True once exactly one reply record answers a task and the caller's one receipt job for it completed."""
        replies, ids = self.receipts(job_id)
        assert len(ids) <= len(replies) <= 1, f'{len(replies)} replies and {len(ids)} receipts for one task'
        return len(ids) == 1 and self.app.dispatcher.get(next(iter(ids))).status.value == 'completed'

    def cycle(self, index):
        """One ask through the real CLI and mailbox. Tasks come in pairs: a cold one wakes the worker and the next one
        must run on the instance it left resident, unless the worker idled out first (a missed warm sample, counted as
        cold); an odd final task is an unpaired cold one. CCBD's acceptance, the worker's verified readiness, the model
        request, completion, the caller's receipt and hibernation are timed apart, each only when it was observed."""
        from ccbd.api_models import TargetKind
        loop, dispatcher, slot, target = self.loop, self.app.dispatcher, self.workers[self.target], self.target
        state, ops = dispatcher._state, self.ops
        token = uuid.uuid4().hex
        loop.expect(target, token)
        planned = index % 2 == 0  # even tasks find the worker hibernated, odd ones still resident
        if planned:
            until('worker resting', lambda: self.resting(target) and self.exited(target), 60)
        wakes = sum(operation == 'wake' for operation, _, _ in ops)
        at, marks, stop = {}, {}, threading.Event()  # marks: job id -> what the watcher saw of that one job

        def watch():
            while not stop.is_set():
                now = time.monotonic()
                active = state.active_job_for(TargetKind.AGENT, target)
                live = {job for job in (*state.queued_items_for(TargetKind.AGENT, target), active) if job}
                for job in live:
                    marks.setdefault(job, {}).setdefault('accepted', now)
                if active in live:
                    marks[active].setdefault('running', now)
                ready = slot.ready
                if ready is not None and ready[1] in marks:  # the daemon verified the resident for this very task
                    marks[ready[1]].setdefault('verified', now)
                    marks[ready[1]].setdefault('native', (ready[2], ready[3]))
                if marks and all('running' in took for took in marks.values()) and not any(job in live for job in marks):
                    for took in marks.values():
                        took.setdefault('settled', now)
                stop.wait(POLL_S)

        peak = Sampler(self.owners[target]).start()
        watcher = threading.Thread(target=watch, daemon=True)
        watcher.start()
        started = at['start'] = time.monotonic()
        wall = time.time()
        try:
            self.ask(token)  # the CLI returns once CCBD took the task
            at['ack'] = time.monotonic()
            ids = until('task record', lambda: task_job(dispatcher._job_store.list_agent(target), token), 10)
            assert len(ids) == 1, f'{len(ids)} jobs carry the task'
            job_id = ids.pop()
            terminal = ('completed', 'failed', 'cancelled', 'incomplete')

            def finished():  # the task's own record, once CCBD wrote its outcome
                found = dispatcher.get(job_id)
                return found if found is not None and found.status.value in terminal else None

            until('task settled', lambda: 'settled' in marks.get(job_id, ()) or finished() is not None, 60)
        finally:
            stop.set()
            watcher.join(5)
        assert not watcher.is_alive()
        assert set(marks) <= {job_id}, 'the watcher saw a job that does not carry the task'
        job = until('task completed', finished, 60)
        assert job.status.value == 'completed', f'task {job.status.value}'
        at.update(marks.get(job_id, {}))
        native = at.pop('native', None)  # the (pid, birth) the daemon verified for this task, when the watcher saw it
        for key, field in (('accepted', 'created_at'), ('settled', 'updated_at')):  # dated by CCBD's own record when the watcher missed them
            if key not in at:
                at[key] = started + datetime.fromisoformat(getattr(job, field)).timestamp() - wall
        self.jobs.append(job_id)
        kernel = natives_below(self.owners[target])
        assert kernel, 'a completed task left no native process below the pane'
        assert native is None or kernel.get(native[0]) == native[1], 'the native the daemon verified is not the one below the pane'
        self.native[target] = {**self.native.get(target, {}), **kernel}  # every native seen stays owed its exit
        until('caller receipt', lambda: self.received(job_id), 60)
        at['receipt'] = time.monotonic()
        peak = peak.finish()
        deliveries = loop.deliveries(target, token)
        assert len(deliveries) == 1, f'{len(deliveries)} native requests carried the task: replay or loss'
        at['model'] = deliveries[0]
        context = [call for call in loop.history(target, 'task') if token in call.seen]
        assert any(all(seen in call.seen for seen in (*self.calls, token)) for call in context), 'an earlier task left the model context'
        self.calls.append(token)
        later = sum(operation == 'wake' for operation, _, _ in ops)
        row = dict(index=index, woke=later > wakes, peak=peak)
        assert later - wakes == row['woke'] and (row['woke'] or not planned), (
            'a task woke a hibernated worker exactly once and a resident one not at all')
        if not row['woke']:  # warm: the instance of the task before, by the daemon's own verification or else by the kernel
            before = self.instance
            assert (before[1] == native if before[1] is not None and native is not None else before[0] == kernel), (
                'a warm task ran on another native instance')
        self.instance = kernel, native
        row['missed'] = row['woke'] and not planned  # meant to find the worker resident, but it had idled out
        if natives_below(self.owners[target]):  # still resident after its task: the worker's memory before any hibernation
            row['idle'] = tree(self.owners[target])
        if not paired(index, self.cycles):  # nothing reuses this instance: its rest is awaited, the native exit included
            until('worker resting', lambda: self.resting(target) and self.exited(target), 60)
            at['rest'] = time.monotonic()
            row['residual'] = tree(self.owners[target])
            row['hibernate'] = at['rest'] - at['settled']
        for key in ('ack', 'accepted', 'verified', 'model', 'settled', 'receipt', 'rest'):  # only what was observed
            if key in at:
                row[key] = at[key] - started
        note(f'mailbox task {index}: {"cold" if row["woke"] else "warm"}')
        return row

    def no_wake_reads(self, managed, reads):
        """Status reads through the daemon's own binding while the worker sleeps, then a quiet window in which the
        daemon itself must neither poll nor wake it."""
        dispatcher, slot, target = self.app.dispatcher, self.workers[self.target], self.target
        binding = managed.Binding(dispatcher, target)  # registry, sidecar, lease and pane are rechecked as the daemon does
        request = dict(operation='status', signature=binding.digest, actor=binding.name, launch=binding.launch, cwd=str(binding.cwd),
                       generation=binding.lease['generation'], project_id=binding.rt.project_id)
        requests, latencies = len(self.loop.history(target)), []
        first = transport.call(binding.socket, request, 5)
        assert first['phase'] == 'hibernated' and first['child'] is None, 'the worker is not asleep'
        for _ in range(reads):
            started = time.monotonic()
            later = transport.call(binding.socket, request, 5)
            latencies.append(time.monotonic() - started)
            assert later['phase'] == 'hibernated' and later['child'] is None and later['checkpoint'] == first['checkpoint'], (
                'a status read changed the sleeping worker')
        before = len(self.ops)
        time.sleep(self.silence)
        daemon = [operation for operation, _, _ in self.ops[before:]]
        assert all(operation == 'status' for operation in daemon), 'the daemon acted on a sleeping worker without demand'
        assert self.resting(target) and slot.summary['residency_state'] == 'hibernated', 'the worker woke without demand'
        assert len(self.loop.history(target)) == requests, 'a status read reached the model'
        return dict(no_wake_reads=reads, status_ms=spread(latencies), daemon_requests_in_silence=len(daemon))

    def benchmark(self, cycles, reads):
        """The smoke's project from mount to unmount, with ``cycles`` tasks in cold/warm pairs."""
        from ccbd.services.dispatcher_runtime.residency_runtime import managed
        from ccbd.services.dispatcher_runtime.reply_delivery_runtime.common import is_reply_delivery_job
        from project_command_trust import approve_project_commands
        if time.monotonic() >= END:  # the supervised layer spent the run's budget: nothing is mounted
            raise TimeoutError('mailbox budget spent')
        os.environ.update(CCB_TMUX_SOCKET_PATH=self.sock, CCB_CCBD_IDLE_FULL_HEARTBEAT_INTERVAL_S='0.1',
                          CCB_TEST_ROOTS=str(self.root), CCB_SOURCE_ALLOWED_ROOTS=str(self.root))
        self.write_config()
        approve_project_commands(self.root)
        self.ops, self.jobs, self.instance, self.cycles = [], [], None, cycles
        restore = lambda: None
        try:
            self.mount()
            restore = self.time_daemon(managed)
            assert not self.children(self.target), 'an ondemand worker started a native child before its first task'
            rows = [self.cycle(index) for index in range(cycles)]
            self.sleep_proof()  # the smoke's own proof: the original session, a fresh record, the queue API, no child
            dispatcher = self.app.dispatcher
            linked = [self.receipts(job) for job in self.jobs]
            assert all(len(replies) == 1 and len(ids) == 1 for replies, ids in linked), 'a task has not exactly one reply and one receipt'
            received = {job for _, ids in linked for job in ids}
            assert all(dispatcher.get(job).status.value == 'completed' for job in received), 'caller receipts incomplete'
            delivered = {record.job_id for record in dispatcher._job_store.list_agent(self.caller) if is_reply_delivery_job(record)}
            assert delivered == received, 'the caller was delivered a reply that answers no task'
            quiet = self.no_wake_reads(managed, reads) if isinstance(self.workers[self.target], managed.ManagedSlot) else dict(no_wake_reads=0)
        finally:
            restore()
            self.loop.release.set()
            try:
                self.unmount()
            finally:
                if self.panes:
                    subprocess.run(['tmux', '-S', self.sock, 'kill-server'], capture_output=True, timeout=3)
        return dict(layer='mailbox', provider=self.actors[1][1], caller=self.actors[0][1], mount_ms=round(self.mounts[0] * 1000, 1),
                    loopback=self.loop.counts(), **measure(rows, self.ops), **quiet)


def parse():
    parser = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    parser.add_argument('--cold', type=int, default=3, help='supervised cold cycles: wake, a task, the warm tasks, sleep (default 3)')
    parser.add_argument('--warm', type=int, default=1, help='tasks on the instance each cold cycle opened (default 1)')
    parser.add_argument('--reads', type=int, default=20, help='status reads while no child exists, before each cold cycle (default 20)')
    parser.add_argument('--restarts', type=int, default=1, help='same-session restarts of the Pi driver alone after the cycles (default 1)')
    parser.add_argument('--mailbox', type=int, default=2, help='tasks through the real ask CLI and CCBD daemon (default 2)')
    parser.add_argument('--alpha', default=OMP, help='provider of the calling actor (default omp)')
    parser.add_argument('--beta', default=PI, help='provider of the asked worker (default pi)')
    parser.add_argument('--idle', type=float, default=5., help='idle seconds before a mailbox worker hibernates (default 5: longer than '
                        'a caller receipt, so the paired warm task finds the worker resident; a shorter one misses warm samples)')
    parser.add_argument('--silence', type=float, default=1., help='seconds to watch a sleeping mailbox worker for daemon traffic')
    parser.add_argument('--deadline', type=float, default=900., help='whole-run budget in seconds')
    parser.add_argument('--root', help='existing directory for the unique temporary root')
    parser.add_argument('--keep', action='store_true', help='keep the temporary root')
    parser.add_argument('--verbose', action='store_true', help='print one line per cycle')
    args = parser.parse_args()
    if (min(args.cold, args.warm, args.reads, args.restarts, args.mailbox) < 0 or args.restarts > args.cold
            or not (args.cold or args.mailbox)):
        raise SystemExit('counts must not be negative, restarts need as many cold cycles, and one measurement is needed')
    return args


def paths(text):
    """A failure reason with every absolute path reduced to a placeholder."""
    return re.sub(r'(?<![\w])/[\w.\-/]+', '<path>', text)


def report(layer, run, root):
    """One measurement: its row printed as a JSON line, a failure as its type, place and redacted reason."""
    try:
        row = run()
    except Exception as exc:
        frame = traceback.extract_tb(exc.__traceback__)[-1]
        print('FAIL', layer, type(exc).__name__, f'{Path(frame.filename).name}:{frame.lineno}', paths(redact(exc, root)), flush=True)
        return None
    print(layer, json.dumps(row, sort_keys=True), flush=True)
    return row


def leftover():
    """Live processes of the namespace other than PID 1: every one was started by this run."""
    found = []
    for entry in os.scandir('/proc'):
        if not entry.name.isdigit() or entry.name == '1':
            continue
        try:
            transport.process(int(entry.name))
        except ProcessLookupError:
            continue
        found.append(int(entry.name))
    return found


def main():
    global END, VERBOSE
    args = parse()
    VERBOSE = args.verbose
    if not isolated():
        raise SystemExit('requires isolated PID and network namespaces: unshare -Urnpf --mount-proc env -i PATH="$PATH" ...')
    if args.root and not Path(args.root).is_dir():
        raise SystemExit('--root must be an existing directory')
    if not shutil.which(PI):
        raise SystemExit(f'{PI} is not on PATH')
    END = time.monotonic() + args.deadline
    root = Path(tempfile.mkdtemp(prefix='r-', dir=args.root)).resolve()
    path = os.environ['PATH']
    os.environ.clear()
    os.environ.update(PATH=path, HOME=str(root), LANG='C.UTF-8', TERM='xterm-256color', TMPDIR=str(root), XDG_RUNTIME_DIR=str(root),
                      PYTHONDONTWRITEBYTECODE='1', NO_UPDATE_NOTIFIER='1')
    os.chdir(root)
    actors = [settings_of(f'alpha={args.alpha}', 'ondemand'), settings_of(f'beta={args.beta}', 'ondemand')]
    rows, remaining = [], []
    try:
        with Counter() as loop:
            if args.cold:
                rows.append(report('supervised', lambda: Supervised(root, loop, warm=args.warm, reads=args.reads).run(args.cold, args.restarts),
                                   root))
            if args.mailbox:
                (root / 'mailbox').mkdir()
                worker = Mailbox(root / 'mailbox', loop, actors, idle=args.idle, silence=args.silence,
                                 deadline=END - time.monotonic())  # what the supervised layer left of the budget
                rows.append(report('mailbox', lambda: worker.benchmark(args.mailbox, args.reads), root))
    finally:
        try:  # a tmux server or a provider told to stop may take a moment to leave
            until('leftover process', lambda: not leftover(), 5)
        except TimeoutError:
            pass
        remaining = leftover()
        if not args.keep:
            shutil.rmtree(root, ignore_errors=True)
    ok = all(rows) and not remaining
    cycles = sum(row.get('delivered', row.get('tasks', 0)) for row in rows if row)
    print('RESULT', 'ok' if ok else 'failed', f'cycles={cycles}', f'leftover_processes={len(remaining)}', flush=True)
    raise SystemExit(0 if ok else 1)


if __name__ == '__main__':
    main()