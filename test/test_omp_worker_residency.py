from dataclasses import replace
from contextlib import contextmanager
import json
import os
import select
import socket
import struct
import subprocess
import sys
import time
from types import SimpleNamespace as NS
import threading

import pytest

from agents.models import AgentState
from agents.models_runtime.config_runtime.residency import ResidencyConfig
from ccbd.services.dispatcher_runtime.residency_runtime import workers as w
from ccbd.services.dispatcher_runtime.residency_runtime.models import ResidencyReason
from ccbd.services.dispatcher_runtime.residency_runtime import omp_recovery as r
from provider_backends.omp.worker import enabled
from provider_backends.omp import worker as worker_module
from provider_backends.omp import worker_tty
from test_ccbd_residency import _dispatcher, _ask
from test_residency_omp_modes import COMMAND, _dead, _request, _worker


def probe(**fields):
    p = dict(residency_version=1, pid=10, runtime_instance_id='instance', session_id='native',
             leaf_id='leaf', session_path='/example', activity_epoch=1, branch_generation=0, state='idle')
    p.update(fields)
    return dict(probe=p, child=10, born=555, phase='resident')


@pytest.mark.parametrize('fields', [dict(state='free'), dict(state='blocked'), dict(state=None),
    dict(leaf_id=None), dict(activity_epoch=None), dict(activity_epoch=True), dict(runtime_instance_id=''),
    dict(pid=11), dict(session_path=None), dict(session_id=''), dict(branch_generation=None),
    dict(branch_generation=False), dict(branch_generation=-1), dict(activity_epoch=-1)])
def test_no_display_status_or_missing_evidence_grants_sleep(fields):
    with pytest.raises(w.Blocked):
        w.native_key(probe(**fields))


@pytest.mark.parametrize('field,value', [('activity_epoch', 2), ('runtime_instance_id', 'other'),
     ('leaf_id', 'new'), ('branch_generation', 2), ('session_id', 'switched')])
def test_activity_and_generation_restart_the_native_idle_interval(field, value):
    assert w.native_key(probe()) != w.native_key(probe(**{field: value}))


@pytest.mark.parametrize('name,role,provider,env', [('frontdesk', None, 'omp', '1'), ('alpha', 'frontdesk', 'omp', '1'),
      ('alpha', None, 'pi', '1'), ('alpha', None, 'omp', ''), ('alpha', None, 'omp', 'true')])
def test_inherited_env_cannot_enable_worker(monkeypatch, name, role, provider, env):
    monkeypatch.setenv('CCB_OMP_WORKER', '1')
    assert not enabled(NS(provider=provider, name=name, role=role, env={'CCB_OMP_WORKER': env}))


@pytest.fixture
def fixture(tmp_path, monkeypatch, request):
    """The worker scaffolding; parametrize ``fixture`` indirectly to hand the project's
    frozen ``[residency]`` timing to the dispatcher the worker and coordinator read it from."""
    d, ctx = _dispatcher(tmp_path / 'fixture', 'omp', residency=getattr(request, 'param', None))
    d._residency.close()
    clock = [0]
    slot = w.WorkerSlot(NS(_dispatcher=d, _closed=False, _monotonic=lambda: clock[0], _lock=threading.Lock()), 'omp')
    rt = d._registry.get('omp')
    d._execution_service = NS(_starting={}, _polling={}, _active={}, _pending_replays={})
    status = probe()
    calls = []
    cp = dict(session_id='native', session_path='/example', leaf_id='leaf')
    def call(op, *, commit=None, **fields):
        if commit:
            commit()
        calls.append(op)
        return status if op == 'status' else {'phase': 'hibernated'}
    binding = NS(identity={'launch':'launch'}, call=call, checkpoint=lambda p: cp, rt=rt, pid=777, born=444)
    monkeypatch.setattr(w, 'Binding', lambda *args: binding)
    yield NS(d=d, ctx=ctx, slot=slot, binding=binding, rt=rt, clock=clock, calls=calls, cp=cp, status=status)
    d._residency.close()


@pytest.mark.parametrize('busy', ['callback', 'queue', 'transaction', 'projection', '_starting', '_active',
                                  '_polling', '_pending_replays', 'reply', 'unknown', 'missing_idle', 'busy'])
def test_scheduler_requires_all_idle_evidence(fixture, busy, monkeypatch):
    f = fixture
    rt = f.rt
    summary = NS(queue_depth=0, pending_reply_count=0, active_inbound_event_id=None, head_inbound_event_id=None)
    stores = w.resolve_stores(f.d)
    monkeypatch.setattr(stores.mailbox, 'load', lambda name: summary)
    w.quiet(f.d, 'omp', rt, 0)
    if busy == 'callback':
        monkeypatch.setattr(f.d._message_bureau, 'pending_callback_edges', lambda: [NS(parent_agent='omp',
                            callback_target_agent='other', original_caller='other')])
    elif busy == 'queue':
        f.d._state.enqueue('omp', 'pending')
    elif busy == 'transaction':
        f.d._layout.ccbd_dir.mkdir(parents=True, exist_ok=True)
        (f.d._layout.ccbd_dir / 'pending-terminal.json').touch()
    elif busy == 'projection':
        f.d._reply_projection_pending = True
    elif busy.startswith('_'):
        getattr(f.d._execution_service, busy)['orphan'] = True
    elif busy == 'reply':
        summary.pending_reply_count = 1
    elif busy == 'unknown':
        monkeypatch.setattr(stores.mailbox, 'load', lambda name: None)
    elif busy == 'missing_idle':
        rt = replace(rt, dispatch_idle_since=None)
    else:
        rt = replace(rt, state=AgentState.BUSY)
    with pytest.raises(w.Blocked):
        w.quiet(f.d, 'omp', rt, 0)


def test_arrival_between_probe_and_commit_revokes_sleep(fixture, monkeypatch):
    f = fixture
    monkeypatch.setattr(f.slot, 'guard', lambda *a: None)
    checks = []
    def quiet(d, name, *a):
        checks.append(name)
        if len(checks) == 2:
            d._state.enqueue(name, 'new')
        w.require(not d._state.has_outstanding(name), 'late_arrival')
    monkeypatch.setattr(w, 'quiet', quiet)
    idle = NS(reason=ResidencyReason.IDLE, pending_count=0, summary_drift=False)
    f.slot.observe(idle)
    f.clock[0] += 1800
    f.slot.observe(idle)
    assert f.slot.summary['residency_reason'] == 'late_arrival'
    assert 'sleep' not in f.calls and not f.slot.can_claim()
    assert not f.slot.path.exists()


@pytest.mark.parametrize('race', ['cancel', 'stop', 'closed', 'conflict', 'history', 'drain', 'disabled', 'manual'])
def test_no_spawn_when_demand_or_checkpoint_invalidated(fixture, race, monkeypatch):
    f = fixture
    f.d._execution_service = None
    receipt = f.d.submit(_ask(f.ctx, 'omp'))
    head = w.scan_demand(f.d, 'omp').head
    f.status.update(phase='hibernated')
    f.slot._save(f.binding, 'hibernated', f.cp, 'old')
    if race == 'cancel':
        f.d.cancel(receipt.jobs[0].job_id)
        monkeypatch.setattr(f.slot, 'guard', lambda *args: None)
    elif race == 'drain':
        from ccbd.reload_drain import DrainBounds, DrainIntent, DrainQueue, DrainQueueStore, DrainRecord
        bounds = DrainBounds()
        intent = DrainIntent(intent_id='new', intent_kind='unload', agent_name='omp', created_at_s=0.0)
        record = DrainRecord.pending(intent, bounds=bounds, now_s=0.0)
        DrainQueueStore(f.d._layout).save(DrainQueue(bounds=bounds, records=(record,)))
    elif race == 'manual':
        f.d._registry.upsert_authority(replace(f.rt, state=AgentState.STOPPED, desired_state='stopped'))
    elif race == 'disabled':
        f.d._config.agents['omp'] = replace(f.d._config.agents['omp'], dispatch_disabled=True)
    elif race == 'stop':
        f.d._dispatch_suspended_fn = lambda: True
    elif race == 'closed':
        f.slot.owner._closed = True
    elif race == 'conflict':
        f.binding.identity['launch'] = 'wrong'
    else:
        f.binding.checkpoint = lambda p: dict(f.cp, leaf_id='other')
    with pytest.raises(w.Blocked):
        f.slot.activate(NS(head=head))
    assert 'wake' not in f.calls and not f.slot.can_claim() and f.slot.path.exists()


def test_demand_cancelled_after_spawn_settles_without_claim(fixture, monkeypatch):
    f = fixture
    f.status.update(phase='waking')
    f.slot._save(f.binding, 'waking', f.cp, 'old')
    monkeypatch.setattr(f.slot, 'guard', lambda *args: None)
    monkeypatch.setattr(w.resolve_stores(f.d).mailbox, 'load', lambda name: NS(
        queue_depth=0, pending_reply_count=0, active_inbound_event_id=None, head_inbound_event_id=None))
    f.slot.observe(NS(reason=ResidencyReason.IDLE, pending_count=0, summary_drift=False))
    assert f.calls == ['status', 'publish'] and not f.slot.path.exists()
    assert f.slot.summary['residency_state'] == 'resident' and not f.slot.can_claim()


@pytest.mark.parametrize('change', ['adopt', 'owner', 'generation', 'session', 'external', 'stale'])
def test_only_daemon_adoption_can_move_checkpoint(fixture, change):
    f = fixture
    before = replace(f.rt, daemon_generation=4, binding_generation=6, runtime_generation=6)
    after = replace(before, daemon_generation=5, binding_generation=7, runtime_generation=7,
                    started_at='2026-01-01T00:00:00+00:00')
    f.binding.identity.update(project_id=before.project_id, actor='omp', binding=6, runtime=6, daemon=4,
                              pane=before.pane_id, socket=before.tmux_socket_path)
    f.slot._save(f.binding, 'hibernated', f.cp, 'old')
    if change == 'owner':
        after = replace(after, runtime_pid=555)
    elif change == 'generation':
        after = replace(after, runtime_generation=8)
    elif change == 'session':
        after = replace(after, session_id='other')
    elif change == 'external':
        after = replace(after, binding_source='external-attach')
    elif change == 'stale':
        before = replace(before, daemon_generation=3)
    w.adopt_checkpoint(f.d._layout, before, after)
    f.binding.identity.update(binding=7, runtime=7, daemon=5)
    if change == 'adopt':
        assert f.slot._load(f.binding)['checkpoint'] == f.cp
    else:
        with pytest.raises(w.Blocked, match='owner_changed'):
            f.slot._load(f.binding)


@pytest.mark.parametrize('field', ['session_path', 'session_id', 'history_leaf_id', 'fingerprint'])
def test_different_conversation_cannot_be_published_after_wake(fixture, field):
    f = fixture
    cp = dict(f.cp, fingerprint='original', history_leaf_id='last')
    f.binding.checkpoint = lambda p: dict(cp, leaf_id='activation', **{field: 'other'})
    with pytest.raises(w.Blocked, match='resume_mismatch'):
        f.slot._confirm_history(f.binding, probe()['probe'], cp)


@pytest.mark.parametrize('busy', ['native_busy', 'budget', 'unknown_state'])
def test_long_turn_or_budget_wait_does_not_strand_a_queued_request(fixture, busy, monkeypatch):
    from test_ccbd_residency import StubBudget, _attach
    from ccbd.services.dispatcher_runtime.residency_runtime.coordinator import BackoffPolicy
    f = fixture
    f.d._execution_service = None
    job = f.d.submit(_ask(f.ctx, 'omp')).jobs[0]
    f.d._config.agents['omp'] = replace(f.d._config.agents['omp'], env={'CCB_OMP_WORKER': '1'})
    host = StubBudget(available=busy != 'budget')
    coord, executor = _attach(f.d, host_budget=host, project_budget=StubBudget(), backoff=BackoffPolicy(max_failures=1))
    worker = coord._workers['omp']
    monkeypatch.setattr(worker, 'guard', lambda *args: None)
    if busy != 'budget':
        f.status['probe'].update(state='blocked', reason=busy)
    coord.reconcile()
    executor.run_all()
    executor.release_backoff()
    executor.run_all()
    assert not worker.can_claim() and 'wake' not in f.calls
    # No dispatcher tick in this fixture: admission alone must not start it.
    assert f.d.get(job.job_id).status.value == 'accepted'
    assert job.job_id in f.d._state.queued_items_for(w.TargetKind.AGENT, 'omp')
    if busy == 'unknown_state':
        assert not executor.delayed
        return
    assert executor.delayed['omp'] > 0
    host.available = True
    f.status.update(probe())
    executor.release_backoff()
    executor.run_all()
    assert worker.ready and worker.ready[1] == job.job_id and 'wake' not in f.calls


@pytest.mark.parametrize('arg', ['--session-dir=/other', '--no-session', '--mode', '--print', '-p', '--', '--resume'])
def test_worker_refuses_incompatible_cli_modes(tmp_path, monkeypatch, arg):
    from provider_backends.omp import launcher
    monkeypatch.setattr(launcher, 'provider_start_parts', lambda _: ['omp'])
    monkeypatch.setattr(launcher, '_materialize_completion_extension', lambda *a, **kw: None)
    monkeypatch.setattr(launcher, '_materialize_terminal_overlay', lambda *a, **kw: None)
    spec = NS(provider='omp', name='demo', role=None, startup_args=(arg,), provider_command_template=None,
              env={'CCB_OMP_WORKER': '1'})
    with pytest.raises(ValueError, match='dedicated Linux OMP'):
        launcher._build_start_cmd(launcher._launch_config(), NS(restore=False), spec, tmp_path, 'launch',
                                  prepared_state={'omp_worker_lease': str(tmp_path / 'lease')})


# --- native display -----------------------------------------------------------------------------

BEFORE = dict(pid=4242, runtime_instance_id='instance', session_id='native', session_path='/example', leaf_id='leaf',
              branch_generation=0, activity_epoch=1)
CHECKPOINT = dict(session_id='native', session_path='/example', leaf_id='leaf')


class Done(BaseException):
    """Ends the worker's loop once every prepared step ran."""


def _serve(worker, steps):
    """Run the worker's own loop: a dict is one daemon request, a callable runs on an idle tick."""
    pending = []
    for step in steps:
        if isinstance(step, dict):
            server, client = socket.socketpair()
            worker_module.send(client, dict(actor='alpha', launch='launch', signature='digest', generation=3,
                                            project_id='proj', cwd=os.getcwd(), **step))
            client.close()
            step = server
        pending.append(step)

    def accept():
        step = pending.pop(0) if pending else None
        if step is None:
            raise Done
        if callable(step):
            step()
            raise TimeoutError
        return step, None

    with pytest.raises(Done):
        worker.serve(NS(accept=accept))


class Display:
    """A recorder standing in for the pane's terminal: the relay of the child's native screen, no keyboard."""

    interactive = False

    def __init__(self):
        self.calls, self.published = [], False

    def size(self):
        return worker_tty.HEADLESS_SIZE

    def attach(self, master):
        self.calls.append(('attach', master))

    def freeze(self, expected_input_epoch=None):
        self.calls.append('freeze')
        return True

    def publish(self):
        self.published = True
        self.calls.append('publish')

    def thaw(self):
        self.calls.append('thaw')

    def detach(self, *, sleeping):
        self.calls.append(('detach', sleeping))


def test_publication_opens_the_keyboard_of_the_waking_child(tmp_path, monkeypatch):
    worker = _worker(tmp_path, monkeypatch)
    display = worker.display = Display()
    _request(worker, operation='wake', checkpoint=None)
    assert display.calls == []  # waking: the pane's keys are a draft, never the child's
    monkeypatch.setattr(worker, 'native', lambda operation, **fields: dict(state='idle', pid=4242))
    assert _request(worker, operation='publish', checkpoint=None, pid=4242)['phase'] == 'resident'
    assert display.calls == ['publish'] and display.published


def test_sleep_refused_by_the_keyboard_keeps_the_same_child_resident_and_answers_with_a_fresh_probe(
        tmp_path, monkeypatch):
    worker = _worker(tmp_path, monkeypatch, cold=False)
    display = worker.display = Display()

    def refused(expected_input_epoch=None):
        display.calls.append(('freeze', expected_input_epoch))
        return False  # input newer than the daemon judged, or still on its way

    probes = []
    display.freeze = refused
    monkeypatch.setattr(worker, 'native', lambda operation, **fields: (
        probes.append(operation) or dict(state='idle', pid=4242, input_epoch=8)))
    worker.child = NS(pid=4242, poll=lambda: None)
    before = dict(BEFORE, input_epoch=7)
    assert _request(worker, operation='sleep', before=before, born=7, checkpoint=CHECKPOINT) == dict(
        phase='resident', child=4242, born=7, probe=dict(state='idle', pid=4242, input_epoch=8))
    assert display.calls == [('freeze', 7)] and probes == ['residency_probe']
    assert worker.phase == 'resident' and worker.saved is None


def test_sleep_closes_the_display_boundary_before_the_exit_request_and_drops_it_on_confirmation(
        tmp_path, monkeypatch):
    worker = _worker(tmp_path, monkeypatch, cold=False)
    display = worker.display = Display()

    def native(operation, **fields):
        display.calls.append(operation)
        return dict(state='exiting', pid=4242, runtime_instance_id='instance', session_id='native')

    monkeypatch.setattr(worker, 'native', native)
    worker.child = NS(pid=4242, poll=lambda: None, wait=lambda timeout: display.calls.append('wait'))
    assert _request(worker, operation='sleep', before=BEFORE, born=7, checkpoint=CHECKPOINT) == dict(
        phase='hibernated', child=4242, born=7)
    assert display.calls == ['freeze', 'residency_exit', 'wait', ('detach', True)]


def test_a_refused_exit_hands_the_child_its_screen_back_and_keeps_it_resident(tmp_path, monkeypatch):
    worker = _worker(tmp_path, monkeypatch, cold=False)
    display = worker.display = Display()
    monkeypatch.setattr(worker, 'native', lambda operation, **fields: (
        display.calls.append(operation) or dict(state='blocked', pid=4242)))
    assert _request(worker, operation='sleep', before=BEFORE, born=7, checkpoint=CHECKPOINT) == dict(
        phase='resident', child=4242, born=7)
    assert display.calls == ['freeze', 'residency_exit', 'thaw'] and worker.saved is None


@pytest.mark.parametrize('release', ['probe', 'exit'])
def test_an_unfinished_sleep_holds_the_boundary_until_an_authenticated_step_settles_it(tmp_path, monkeypatch, release):
    worker = _worker(tmp_path, monkeypatch, cold=False)
    display = worker.display = Display()

    def never(timeout):
        raise subprocess.TimeoutExpired('omp', timeout)

    def native(operation, **fields):
        display.calls.append(operation)
        return dict(state='exiting' if operation == 'residency_exit' else 'idle', pid=4242,
                    runtime_instance_id='instance', session_id='native')

    def exited():
        worker.child = NS(pid=4242, poll=lambda: 0)

    monkeypatch.setattr(worker, 'native', native)
    worker.child = NS(pid=4242, poll=lambda: None, wait=never)
    later = dict(operation='status') if release == 'probe' else exited
    _serve(worker, [dict(operation='sleep', before=BEFORE, born=7, checkpoint=CHECKPOINT), later])
    # The boundary closed before the blocking exit and holds while the child lives: only the
    # daemon's idle probe or the child's own end opens or drops it.
    if release == 'probe':
        assert display.calls == ['freeze', 'residency_exit', 'residency_probe', 'thaw', 'residency_probe']
        assert worker.phase == 'resident' and worker.saved is None
    else:
        assert display.calls == ['freeze', 'residency_exit', ('detach', True)]
        assert worker.phase == 'hibernated' and worker.saved == CHECKPOINT


def test_only_a_cooperative_close_drops_what_the_boundary_holds(tmp_path, monkeypatch):
    worker = _worker(tmp_path, monkeypatch, cold=False)
    display = worker.display = Display()
    worker.phase, worker.saved = 'waking', dict(CHECKPOINT)
    _dead(worker)
    worker.settle_exit()  # the wake's own child ended: whatever it wrote was already shown
    assert display.calls == [('detach', False)] and worker.phase == 'hibernated'
    worker.phase, worker.saved, worker.identity = 'waking', None, (4242, 7)
    _dead(worker)
    worker.settle_exit()  # a first launch ended before it was published
    assert display.calls[-1] == ('detach', False) and (worker.phase, worker.identity) == ('cold', (None, None))
    display.calls.clear()
    worker.phase = 'resident'
    with pytest.raises(SystemExit):  # the worker ends with its child: nothing is drawn over its last output
        worker.settle_exit()
    assert display.calls == []


@pytest.mark.skipif(sys.platform != 'linux', reason='dedicated OMP workers run on Linux only')
def test_the_worker_keeps_the_screen_of_a_real_child_over_sleep_and_wake(tmp_path, monkeypatch):
    fake = _worker(tmp_path, monkeypatch)  # the lease and the environment of a worker
    with pane(monkeypatch) as (display, outer, _child, _end):
        command = ['sh', '-c', 'if [ "$1" = --resume ]; then printf restored; else printf first; fi; sleep 30', 'omp']
        display.banner()
        worker = worker_module.Worker(fake.lease, 'digest', command, cold=True, display=display)

        def native(operation, **fields):
            if operation == 'residency_exit':
                worker.child.terminate()  # the provider's cooperative exit
                return dict(state='exiting', pid=worker.identity[0])
            return dict(state='idle', pid=worker.identity[0], runtime_instance_id='instance', session_id='native')

        monkeypatch.setattr(worker, 'native', native)
        assert _request(worker) == dict(phase='cold', child=None, born=None)
        assert _request(worker, operation='wake', checkpoint=None)['phase'] == 'waking'  # the first launch
        receive(outer, worker_tty.CLEAR + b'first')
        first, born = worker.identity
        assert _request(worker, operation='publish', checkpoint=None, pid=first)['phase'] == 'resident'
        assert _request(worker, operation='sleep', before=dict(BEFORE, pid=first), born=born,
                        checkpoint=CHECKPOINT) == dict(phase='hibernated', child=first, born=born)
        receive(outer, worker_tty.RETAIN)
        quiet(outer)  # nothing the provider wrote on its way out reached the pane
        assert _request(worker, operation='wake', checkpoint=CHECKPOINT)['phase'] == 'waking'
        receive(outer, b'restored')  # the retained frame stayed until the restored provider's own output
        assert worker.identity[0] != first


# Real PTYs for the display boundary; no provider or daemon processes.

def eventually(predicate):
    deadline = time.monotonic() + 3
    while not predicate():
        assert time.monotonic() < deadline, 'the relay did not make progress'
        time.sleep(0.005)


def receive(fd, expected):
    data = b''
    while len(data) < len(expected):
        assert select.select([fd], [], [], 3)[0], data
        chunk = os.read(fd, 65536)
        assert chunk
        data += chunk
    assert data == expected


def quiet(fd):
    """Nothing more reached the pane."""
    assert not select.select([fd], [], [], 0.15)[0]


def refuses(fd):
    """A closed child terminal takes no writes. The close lands once the relay's poll in flight on it
    returns, so a write may still be accepted for a moment before it is refused."""
    deadline = time.monotonic() + 3
    while True:
        try:
            os.write(fd, b'late')
        except OSError:
            return
        assert time.monotonic() < deadline, 'the closed terminal still takes writes'
        time.sleep(0.01)


@contextmanager
def pane(monkeypatch, term='xterm-256color'):
    """A 28x66 pane terminal on the worker's stdout, the relay under test drawing on it. ``child``
    attaches the PTY of a new child and returns its slave; ``end`` closes one."""
    import fcntl
    import termios
    import tty
    monkeypatch.setenv('TERM', term)
    outer, terminal = os.openpty()
    fcntl.ioctl(terminal, termios.TIOCSWINSZ, struct.pack('HHHH', 28, 66, 0, 0))
    saved, original = os.dup(1), termios.tcgetattr(terminal)
    os.dup2(terminal, 1)
    children, display = set(), None
    try:
        display = worker_tty.NativeDisplay()

        def child():
            master, slave = os.openpty()
            tty.setraw(slave, termios.TCSANOW)
            children.add(slave)
            display.attach(master)
            return slave

        def end(slave):
            children.discard(slave)
            os.close(slave)

        yield display, outer, child, end
    finally:
        if display is not None:
            display.close()
        termios.tcflush(1, termios.TCIFLUSH)
        os.dup2(saved, 1)
        os.close(saved)
        assert termios.tcgetattr(terminal) == original  # the pane's own modes return with the worker
        for fd in (outer, terminal, *children):
            os.close(fd)


@pytest.mark.skipif(sys.platform != 'linux', reason='dedicated OMP workers run on Linux only')
def test_the_childs_screen_reaches_the_pane_byte_for_byte_at_its_size_and_an_unpaired_input_is_never_read(monkeypatch):
    import fcntl
    import termios
    with pane(monkeypatch) as (display, outer, child, end):
        assert display.enabled and not display.interactive and display.size() == (28, 66)
        slave = child()
        assert fcntl.ioctl(slave, termios.TIOCGWINSZ, bytes(8))[:4] == struct.pack('HH', 28, 66)
        screen = 'request\r\n\x1b[32m回答\x1b[0m · tool result\r\n'.encode()
        os.write(slave, screen)
        receive(outer, screen)  # no clear, status, footer or mailbox note before or around the native bytes
        fcntl.ioctl(1, termios.TIOCSWINSZ, struct.pack('HHHH', 34, 120, 0, 0))  # the pane grows
        eventually(lambda: fcntl.ioctl(slave, termios.TIOCGWINSZ, bytes(8))[:4] == struct.pack('HH', 34, 120))
        quiet(outer)  # and draws nothing of its own
        os.write(outer, b'typed\x03\x1b[A\r')  # typed at the pane: its input terminal is not the child's display's
        time.sleep(0.1)
        assert not select.select([slave], [], [], 0)[0]  # an output-only pane forwards nothing
        quiet(outer)  # never echoed over the frame
        end(slave)


@pytest.mark.skipif(sys.platform != 'linux', reason='dedicated OMP workers run on Linux only')
def test_a_confirmed_sleep_keeps_the_last_real_frame_until_the_restored_provider_replaces_it(monkeypatch):
    with pane(monkeypatch) as (display, outer, child, end):
        slave = child()
        os.write(slave, b'request\r\nanswer\r\n')
        receive(outer, b'request\r\nanswer\r\n')
        with display._lock:  # the pump cannot have read it yet: what the child wrote before the boundary is shown
            os.write(slave, b'tool result\r\n')
            display.freeze()
        os.write(slave, b'\x1b[?25l\x1b[2J\x1b[H\x1b[?1049l\r\ngoodbye\x1b[<u')  # the native shutdown
        eventually(lambda: display._held)
        receive(outer, b'tool result\r\n')  # shown before the boundary closed
        quiet(outer)  # the shutdown is held behind the boundary, never forwarded
        display.detach(sleeping=True)  # the worker confirmed the exit
        receive(outer, worker_tty.RETAIN)
        quiet(outer)  # no shutdown byte, clear, cursor move or alternate-screen exit reached the pane
        restored = child()  # the wake
        quiet(outer)  # the retained frame is not cleared ahead of the restored screen
        os.write(restored, b'restored session\r\n')
        receive(outer, b'restored session\r\n')
        end(restored)


@pytest.mark.skipif(sys.platform != 'linux', reason='dedicated OMP workers run on Linux only')
def test_a_refused_sleep_replays_the_held_output_in_order_and_passthrough_resumes(monkeypatch):
    with pane(monkeypatch) as (display, outer, child, end):
        slave = child()
        display.freeze()
        os.write(slave, b'\x1b[?25lrefus')
        eventually(lambda: display._held)
        os.write(slave, b'al\r\n')
        eventually(lambda: bytes(display._held).endswith(b'al\r\n'))
        quiet(outer)
        display.thaw()  # the close was refused: the child keeps its screen
        receive(outer, b'\x1b[?25lrefusal\r\n')  # every held byte, in order
        os.write(slave, b'live again')
        receive(outer, b'live again')
        end(slave)


@pytest.mark.skipif(sys.platform != 'linux', reason='dedicated OMP workers run on Linux only')
def test_the_hold_is_bounded_and_overflows_to_ordered_passthrough(monkeypatch):
    monkeypatch.setattr(worker_tty, 'HOLD_LIMIT', 4096)
    with pane(monkeypatch) as (display, outer, child, end):
        slave = child()
        display.freeze()
        os.write(slave, b'x' * 8192)
        receive(outer, b'x' * 8192)  # preservation gave way; not a byte was dropped
        display.thaw()
        quiet(outer)  # and nothing is replayed twice
        os.write(slave, b'kept flowing')
        receive(outer, b'kept flowing')
        end(slave)


@pytest.mark.skipif(sys.platform != 'linux', reason='dedicated OMP workers run on Linux only')
def test_an_ended_child_shows_its_last_output_and_a_leftover_process_cannot_keep_its_terminal_open(monkeypatch):
    with pane(monkeypatch) as (display, outer, child, end):
        slave = child()
        os.write(slave, b'could not resume: session missing')
        end(slave)
        display.detach(sleeping=False)  # the child's last output is awaited
        assert display._master is None
        receive(outer, b'could not resume: session missing')
        monkeypatch.setattr(worker_tty, 'EOF_S', 0.2)
        slave = child()
        holder = os.dup(slave)  # a process the child left behind keeps the terminal open
        end(slave)
        display.detach(sleeping=False)  # the end never comes: the terminal closes regardless
        assert display._master is None
        refuses(holder)
        os.close(holder)
        slave = child()
        display.freeze()
        holder = os.dup(slave)
        end(slave)
        display.detach(sleeping=True)  # a confirmed close waits for nobody
        assert display._master is None
        refuses(holder)
        os.close(holder)
        receive(outer, worker_tty.RETAIN)  # only the mode cleanup reached the pane


@pytest.mark.skipif(sys.platform != 'linux', reason='dedicated OMP workers run on Linux only')
def test_the_workers_banner_gives_way_to_the_first_native_screen_and_nothing_else_is_cleared(monkeypatch):
    with pane(monkeypatch) as (display, outer, child, end):
        display.banner()
        slave = child()
        os.write(slave, b'first launch')
        receive(outer, worker_tty.CLEAR + b'first launch')
        end(slave)
        display.detach(sleeping=False)
        again = child()
        os.write(again, b'next launch')  # whatever the pane kept above it stays
        receive(outer, b'next launch')
        end(again)


@pytest.mark.skipif(sys.platform != 'linux', reason='dedicated OMP workers run on Linux only')
def test_without_a_capable_terminal_nothing_is_drawn_while_the_child_keeps_draining(monkeypatch):
    with pane(monkeypatch, term='dumb') as (display, outer, child, end):
        assert not display.enabled and display.size() == (28, 66)
        slave = child()
        os.set_blocking(slave, False)
        sent = 0
        while sent < 256 * 1024:  # a child nobody watches never blocks on a full terminal
            assert select.select([], [slave], [], 2)[1]
            sent += os.write(slave, b'z' * 4096)
        display.banner()
        display.freeze()
        display.detach(sleeping=True)
        quiet(outer)
        end(slave)
    reader, writer = os.pipe()
    headless = worker_tty.NativeDisplay(fd=reader)
    try:
        assert not headless.enabled and not headless.interactive and headless.size() == worker_tty.HEADLESS_SIZE
    finally:
        headless.close()
        os.close(reader)
        os.close(writer)


def _until(fd, marker):
    data = b''
    while marker not in data:
        assert select.select([fd], [], [], 10)[0], data
        chunk = os.read(fd, 65536)
        assert chunk, data
        data += chunk
    return data

def _isolated(tmp_path, tty, argv, *, keyboard=False):
    """``python -I worker.py`` as the launch runs it, on a pipe or on a 34x120 pane terminal; ``keyboard``
    also makes the pane's terminal the worker's own input."""
    import fcntl
    import pty
    import termios
    lease = tmp_path / 'lease'
    lease.write_text(json.dumps(dict(ccbd_pid=os.getpid(), mount_state='mounted', generation=3, project_id='proj')),
                     encoding='utf-8')
    # The C locale puts Python in UTF-8 mode: the one encoding the banner can be written in.
    env = {key: value for key, value in os.environ.items() if not key.startswith('CCB_')}
    env.update(LC_ALL='C', CCB_OMP_COMPOSER_SOCKET=str(tmp_path / 'editor.sock'), CCB_CALLER_ACTOR='alpha',
               CCB_SESSION_ID='launch', TERM='tmux-256color')
    master, slave = pty.openpty() if tty else (None, None)
    if tty:
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack('HHHH', 34, 120, 0, 0))
    proc = subprocess.Popen([sys.executable, '-I', worker_module.__file__, str(lease), 'digest', *argv],
                            stdin=slave if keyboard else None, stdout=slave or subprocess.PIPE,
                            stderr=subprocess.PIPE, env=env, cwd=tmp_path)
    if tty:
        os.close(slave)
    control, deadline = str(tmp_path / 'editor.worker' / 'control'), time.monotonic() + 10
    while True:
        conn = socket.socket(socket.AF_UNIX)
        try:
            conn.connect(control)
            conn.close()
            return proc, master, control
        except OSError:
            conn.close()
            assert proc.poll() is None, proc.stderr.read().decode()
            assert time.monotonic() < deadline, 'worker never listened'
            time.sleep(0.05)


def _control_request(control, request):
    """One request on its own connection: the worker closes the control socket after every answer."""
    with socket.socket(socket.AF_UNIX) as conn:
        conn.settimeout(10)
        conn.connect(control)
        worker_module.send(conn, request)
        return worker_module.receive(conn)


@pytest.mark.skipif(sys.platform != 'linux', reason='dedicated OMP workers run on Linux only')
@pytest.mark.parametrize('flag', ['--ondemand', '--cold'])
@pytest.mark.parametrize('tty', [False, True])
def test_isolated_childless_worker_shows_one_banner_line_and_never_a_status_frame(tmp_path, tty, flag):
    """``python -I worker.py``: a pipe and a pane terminal both get the one banner line; on a pane the
    first child's own screen replaces it, and no phase, checkpoint or footer of CCB's is ever drawn."""
    proc, master, control = _isolated(tmp_path, tty, [flag, 'true'])
    try:
        if tty:
            assert _until(master, b'\r\n') == (worker_module.BANNER + '\r\n').encode()
        else:
            assert select.select([proc.stdout], [], [], 10)[0], 'no banner'
            assert proc.stdout.readline() == (worker_module.BANNER + '\n').encode()
        status = dict(operation='status', actor='alpha', launch='launch', signature='digest', generation=3,
                      project_id='proj', cwd=str(tmp_path))
        assert _control_request(control, status) == dict(phase='cold', child=None, born=None)
        assert _control_request(control, dict(status, operation='wake', checkpoint=None))['phase'] == 'waking'
        if tty:
            assert _until(master, worker_tty.CLEAR) == worker_tty.CLEAR
        deadline = time.monotonic() + 10
        while True:  # the launch ended before it was published: the pane is childless again
            phase = _control_request(control, status)
            if phase == dict(phase='cold', child=None, born=None):
                break
            assert 'error' in phase or phase['phase'] == 'waking', phase  # an ended child is not probed
            assert time.monotonic() < deadline, phase
            time.sleep(0.05)
        if not tty:
            assert not select.select([proc.stdout], [], [], 0.2)[0]  # nothing but the banner was ever printed
    finally:
        proc.terminate()
        proc.wait(timeout=10)
        if master is not None:
            os.close(master)


@pytest.mark.skipif(sys.platform != 'linux', reason='dedicated OMP workers run on Linux only')
def test_isolated_worker_on_a_pane_with_a_keyboard_draws_nothing_of_its_own(tmp_path):
    """A childless pane whose input is its own terminal prints no banner: the mailbox-only line would be
    untrue there, and nothing of the worker's is ever drawn over a pane that takes a keyboard."""
    proc, master, control = _isolated(tmp_path, True, ['--ondemand', 'true'], keyboard=True)
    try:
        status = dict(operation='status', actor='alpha', launch='launch', signature='digest', generation=3,
                      project_id='proj', cwd=str(tmp_path))
        assert _control_request(control, status) == dict(phase='cold', child=None, born=None)  # serving now
        quiet(master)
    finally:
        proc.terminate()
        proc.wait(timeout=10)
        os.close(master)


@pytest.mark.skipif(sys.platform != 'linux', reason='dedicated OMP workers run on Linux only')
def test_isolated_worker_relays_the_native_screen_at_the_pane_size(tmp_path):
    """A resident worker on a 34x120 pane: the child sees the pane's own size and its output, not a
    status frame, is what the pane shows; the worker ends with a child that exits on its own."""
    proc, master, _ = _isolated(tmp_path, True, ['sh', '-c', 'stty size; printf native'])
    try:
        assert _until(master, b'native') == b'34 120\r\nnative'
        assert proc.wait(timeout=10) == 1
        assert b'OMP worker child exited unexpectedly' in proc.stderr.read()
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=10)
        os.close(master)


# --- due probes on every heartbeat -----------------------------------------------------------------


@pytest.mark.parametrize('fixture', [ResidencyConfig(idle_s=5, probe_interval_s=1)], indirect=True)
def test_due_probes_on_every_heartbeat_sleep_an_idle_worker_at_the_configured_timing(fixture, monkeypatch):
    """Probes every second, idle after 5: the heartbeat after a wake samples the worker, the one five
    seconds later sleeps it, and no dispatcher tick is involved in either."""
    from test_ccbd_residency import Clock, StubBudget, _attach

    f = fixture
    f.d._execution_service = None
    f.d._config.agents['omp'] = replace(f.d._config.agents['omp'], env={'CCB_OMP_WORKER': '1'})
    clock = Clock()
    coordinator, executor = _attach(f.d, monotonic=clock, host_budget=StubBudget(), project_budget=StubBudget())
    worker = coordinator._workers['omp']
    assert (worker.idle_s, worker.probe_interval) == (5, 1)
    monkeypatch.setattr(worker, 'guard', lambda *args: None)
    real_call = f.binding.call

    def call(op, *, commit=None, **fields):
        answer = real_call(op, commit=commit, **fields)
        if op == 'sleep':
            f.status['phase'] = 'hibernated'  # a worker that slept answers so from then on
        elif op == 'held':
            return dict(phase='hibernated', child=10, born=555, checkpoint=f.cp)
        return answer

    monkeypatch.setattr(f.binding, 'call', call)
    monkeypatch.setattr(w, 'quiet', lambda *args, **kwargs: None)  # the dispatcher's idle clock is not this test's
    monkeypatch.setattr(w.resolve_stores(f.d).mailbox, 'load', lambda name: NS(
        queue_depth=0, pending_reply_count=0, active_inbound_event_id=None, head_inbound_event_id=None))
    clock.now = 1000
    worker.activate(None)  # a manual wake left it resident with nothing claimed
    assert (worker.summary['residency_state'], worker.next_probe) == ('resident', 1001)
    beats = []
    for second in range(1001, 1008):  # one maintenance heartbeat per second, none a dispatcher tick
        clock.now = float(second)
        scheduled = len(executor.submissions)
        coordinator.schedule_due_workers()
        executor.run_all()
        beats.append((second, len(executor.submissions) > scheduled, 'sleep' in f.calls,
                      worker.summary['residency_state']))
    assert beats == [(1001, True, False, 'resident'), (1002, True, False, 'resident'),
                     (1003, True, False, 'resident'), (1004, True, False, 'resident'), (1005, True, False, 'resident'),
                     (1006, True, True, 'hibernated'), (1007, True, True, 'hibernated')]
    # A pane at rest is asked again at every probe, read-only: its status, and the checkpoint it holds.
    assert (f.calls.count('status'), f.calls.count('held'), f.calls.count('sleep')) == (8, 1, 1)
    assert coordinator._last_pass_at == float('-inf')


@pytest.mark.parametrize('observation', [
    NS(reason=ResidencyReason.ACTIVE_JOB, pending_count=0, summary_drift=False),
    NS(reason=ResidencyReason.IDLE, pending_count=1, summary_drift=False),
    NS(reason=ResidencyReason.IDLE, pending_count=0, summary_drift=True)])
def test_demand_seen_on_a_due_probe_defers_the_next_one_by_the_probe_interval(fixture, observation):
    f = fixture
    f.slot.probe_interval = 7
    f.clock[0] = 1000
    f.slot.observe(observation)
    assert f.slot.sample is None and f.slot.next_probe == 1007 and f.calls == []


def test_a_published_worker_is_probed_again_after_the_configured_interval(fixture, monkeypatch):
    f = fixture
    f.slot.probe_interval = 7
    monkeypatch.setattr(f.slot, 'guard', lambda *args: None)
    monkeypatch.setattr(w, 'quiet', lambda *args, **kwargs: None)
    f.clock[0] = 1000
    f.slot.activate(None)
    assert (f.slot.summary['residency_state'], f.slot.next_probe) == ('resident', 1007)


# --- a worker that died with its pane: recovery-only authentication ---------------------------------

HELD = dict(session_id='native', session_path='/example', leaf_id='leaf')
EXACT = dict(session_id='native', session_path='/example')
GONE, NEW = 2 ** 24 + 1, 2 ** 24 + 2  # the predecessor's PID and its successor's: nothing holds either
IDLE = NS(reason=ResidencyReason.IDLE, pending_count=0, summary_drift=False)


def _sealed(f, **changes):
    """The complete record of the predecessor's sealed sleep."""
    record = dict(binding=dict(f.predecessor.identity, born_at=41), phase='hibernated', checkpoint=HELD, previous='old')
    record.update(changes)
    w.atomic_write_json(f.path, record)
    return record


@pytest.fixture
def crash(tmp_path, monkeypatch):
    """A worker that died with its pane and the successor supervision respawned in it: a real dispatcher, registry
    and record under its guard; the two bindings, the processes and the successor's answers are doubles."""
    d, ctx = _dispatcher(tmp_path / 'crash', 'omp')
    d._residency.close()
    rt = replace(d._registry.get('omp'), state=AgentState.DEGRADED, health='recovering', reconcile_state='probing')
    d._registry.upsert_authority(rt)
    table = {NEW: (1, 99)}

    def process(pid):
        if pid not in table:
            raise ProcessLookupError(pid)
        return table[pid]

    monkeypatch.setattr(worker_module, 'process', process)
    identity = dict(project_id=rt.project_id, actor='omp', launch='launch', cwd=str(tmp_path), daemon=1,
                    signature='digest', owner=GONE, born_at=None, pane='%1', binding=1, runtime=1, socket='/sock')
    # What the binding allows: read by the predecessor's capture, and again on its own by the successor.
    target, later, armed = [EXACT], [], []
    predecessor = NS(identity=dict(identity), pid=GONE, first_launch=lambda: target[0])
    pane = NS(phase='cold', held=None, imports=HELD, resume=None, cold=True, history='same', calls=[], fail={})

    def call(op, *, commit=None, **fields):
        pane.calls.append(op)
        if op in pane.fail:
            failure = pane.fail[op]
            if isinstance(failure, type):
                raise failure(op)
            raise ConnectionError(failure)  # the worker's own {'error': ...} answer, as the binding raises it
        if op == 'status':
            child = 10 if pane.phase == 'resident' else None
            return dict(phase=pane.phase, child=child, born=5 if child else None)
        if op == 'import_checkpoint':
            if pane.phase != 'cold' or fields['checkpoint'] != HELD:
                raise ConnectionError('ValueError')
            pane.phase, pane.held = 'hibernated', dict(pane.imports)
            return dict(phase='hibernated', child=None, born=None)
        if op == 'held':
            if pane.held is None:
                raise ConnectionError('ValueError')
            return dict(phase='hibernated', child=None, born=None, checkpoint=dict(pane.held))
        if op == 'bound':
            return dict(phase=pane.phase, child=None, born=None, resume=pane.resume, cold=pane.cold)
        raise AssertionError(op)

    def bound():
        # Read as the real binding reads it: the worker's own answer, recorded like every other request.
        answer = call('bound')
        return answer['resume'], answer['cold']

    successor = NS(identity=dict(identity, owner=NEW, born_at=99), pid=NEW, call=call, bound=bound,
                   checkpoint=lambda cp: dict(HELD, fingerprint='other') if pane.history != 'same' else dict(HELD),
                   first_launch=lambda: (later or target)[0])

    class Binding:
        of_dead_pane = staticmethod(lambda dispatcher, name: predecessor)
        for_recovery = classmethod(lambda cls, dispatcher, name, intent: successor)

    monkeypatch.setattr(r, 'Binding', Binding)
    path = d._layout.agent_dir('omp') / 'hibernation.json'
    path.parent.mkdir(parents=True, exist_ok=True)
    session = NS(recover_cold=lambda resume: armed.append(resume) or 'worker --cold')
    yield NS(d=d, ctx=ctx, rt=rt, path=path, pane=pane, target=target, later=later, table=table, armed=armed,
             session=session, predecessor=predecessor, successor=successor)
    d._residency.close()


def test_a_sealed_sleep_is_imported_into_the_pristine_successor_and_the_unchanged_record_moves_to_it(crash):
    f = crash
    _sealed(f)
    intent = r.prepare(f.d, f.rt, f.session)
    assert (intent.record['checkpoint'], intent.owner, intent.resume) == (HELD, (GONE, 41), None)
    # The successor is respawned childless and unbound: nothing is opened before the checkpoint is imported.
    assert f.armed == [None] and f.pane.calls == []
    r.verify(f.d, f.rt, intent)
    assert f.pane.calls == ['status', 'import_checkpoint', 'status', 'held']
    assert json.loads(f.path.read_text(encoding='utf-8')) == dict(
        binding=f.successor.identity, phase='hibernated', checkpoint=HELD, previous='old')
    r.verify(f.d, f.rt, intent)  # asked again by a later pass: the transfer is found done, never repeated
    assert f.pane.calls == ['status', 'import_checkpoint', 'status', 'held', 'status', 'held']


def test_an_import_whose_answer_was_lost_is_not_repeated_and_what_the_successor_holds_stands(crash):
    f = crash
    _sealed(f)
    intent = r.prepare(f.d, f.rt, f.session)
    f.pane.phase, f.pane.held = 'hibernated', dict(HELD)
    r.verify(f.d, f.rt, intent)
    assert f.pane.calls == ['status', 'held']
    assert json.loads(f.path.read_text(encoding='utf-8'))['binding'] == f.successor.identity


@pytest.mark.parametrize('refusal,reason', [
    ('resident', 'successor_not_pristine'), ('waking', 'successor_not_pristine'), ('import_refused', 'ValueError'),
    ('other_checkpoint', 'checkpoint_conflict'), ('history_changed', 'history_changed'), ('record_replaced', 'record_changed'),
    ('another_launch', 'recovery_mismatch'), ('epoch_skipped', 'recovery_mismatch'), ('row_superseded', 'recovery_superseded')])
def test_a_sealed_record_moves_only_through_the_whole_proof(crash, refusal, reason):
    f = crash
    record = _sealed(f)
    intent = r.prepare(f.d, f.rt, f.session)
    assert intent is not None
    if refusal == 'resident':
        f.pane.phase = 'resident'
    elif refusal == 'waking':
        f.pane.phase = 'waking'
    elif refusal == 'import_refused':
        f.pane.fail['import_checkpoint'] = 'ValueError'
    elif refusal == 'other_checkpoint':
        f.pane.imports = dict(HELD, leaf_id='later')
    elif refusal == 'history_changed':
        f.pane.history = 'moved'
    elif refusal == 'record_replaced':
        record = _sealed(f, previous='newer')
    elif refusal == 'another_launch':
        f.successor.identity['launch'] = 'earlier'
    elif refusal == 'epoch_skipped':
        f.successor.identity.update(binding=3, runtime=3)
    with pytest.raises(w.Blocked, match=reason):
        r.verify(f.d, replace(f.rt, pane_id='%9') if refusal == 'row_superseded' else f.rt, intent)
    assert json.loads(f.path.read_text(encoding='utf-8')) == record  # the predecessor's record stays as it is


@pytest.mark.parametrize('pending', [ConnectionRefusedError, FileNotFoundError, TimeoutError])
def test_a_successor_whose_control_socket_is_still_starting_is_pending_never_refused(crash, pending):
    f = crash
    record = _sealed(f)
    intent = r.prepare(f.d, f.rt, f.session)
    f.pane.fail['status'] = pending
    with pytest.raises(ConnectionError, match='worker_starting'):
        r.verify(f.d, f.rt, intent)
    assert json.loads(f.path.read_text(encoding='utf-8')) == record and 'import_checkpoint' not in f.pane.calls


@pytest.mark.parametrize('standing', ['owner_alive', 'quiescing', 'foreign', 'corrupt', 'no_command'])
def test_nothing_is_captured_of_a_predecessor_that_is_not_gone_asleep_in_its_own_pane(crash, standing):
    f = crash
    if standing == 'owner_alive':
        _sealed(f)
        f.table[GONE] = (1, 41)
    elif standing == 'quiescing':
        _sealed(f, phase='quiescing')
    elif standing == 'foreign':
        _sealed(f, binding=dict(f.predecessor.identity, born_at=41, launch='earlier'))
    elif standing == 'corrupt':
        f.path.write_text('{', encoding='utf-8')
    else:
        _sealed(f)

        def refuse(resume):
            raise ValueError('no restart template')

        f.session.recover_cold = refuse
    assert r.prepare(f.d, f.rt, f.session) is None and f.armed == []


def test_a_resident_child_lost_with_the_pane_leaves_no_record_and_the_successor_binds_its_exact_session(crash):
    f = crash
    f.pane.resume = EXACT['session_path']
    intent = r.prepare(f.d, f.rt, f.session)
    assert (intent.record, intent.owner, intent.target) == (None, (GONE, None), EXACT)
    assert f.armed == ['/example']  # the replacement command restores exactly that session
    r.verify(f.d, f.rt, intent)
    assert f.pane.calls == ['status', 'bound'] and not f.path.exists()
    r.arm(f.session, intent)  # a respawn made while the intent is still held binds the same command again
    assert f.armed == ['/example', '/example']


@pytest.mark.parametrize('refusal,reason', [
    ('other_command', 'resume_mismatch'), ('unbound', 'resume_mismatch'), ('sidecar_moved', 'resume_mismatch'),
    ('eager', 'resume_mismatch'), ('waking', 'successor_not_pristine'), ('record_appeared', 'record_conflict')])
def test_a_lost_child_never_opens_another_session_and_never_a_fresh_one(crash, refusal, reason):
    f = crash
    f.pane.resume = EXACT['session_path']
    intent = r.prepare(f.d, f.rt, f.session)
    if refusal == 'other_command':
        f.pane.resume = '/elsewhere'
    elif refusal == 'unbound':
        f.pane.resume = None
    elif refusal == 'sidecar_moved':
        f.later.append({})
    elif refusal == 'eager':
        f.pane.cold = False
    elif refusal == 'waking':
        f.pane.phase = 'waking'
    else:
        _sealed(f)
    with pytest.raises(w.Blocked, match=reason):
        r.verify(f.d, f.rt, intent)
    assert 'import_checkpoint' not in f.pane.calls
    assert f.path.exists() is (refusal == 'record_appeared')  # a record that is not ours is neither moved nor dropped


def test_a_lost_child_whose_history_cannot_be_proven_blocks_instead_of_starting_fresh(crash):
    f = crash
    f.target[0] = None
    intent = r.prepare(f.d, f.rt, f.session)
    assert intent.target is None and f.armed == [None]
    with pytest.raises(w.Blocked, match='history_without_checkpoint'):
        r.verify(f.d, f.rt, intent)
    assert f.pane.calls == [] and not f.path.exists()


def test_a_launch_that_restores_nothing_by_its_own_record_recovers_childless(crash):
    f = crash
    f.target[0] = {}
    intent = r.prepare(f.d, f.rt, f.session)
    r.verify(f.d, f.rt, intent)
    assert (intent.target, f.armed, f.pane.calls) == ({}, [None], ['status', 'bound']) and not f.path.exists()


@pytest.mark.parametrize('change', [
    dict(), dict(state=AgentState.IDLE), dict(health='healthy'), dict(reconcile_state='recovering'),
    dict(pane_state='dead'), dict(project_id='other'), dict(pane_id='%2'), dict(tmux_socket_path='/other'),
    dict(daemon_generation=2)])
def test_only_the_recovery_row_in_progress_of_the_captured_pane_binds_a_successor(change):
    fields = dict(state=AgentState.DEGRADED, health='recovering', reconcile_state='probing', pane_state='alive',
                  project_id='proj', pane_id='%1', tmux_socket_path='/sock', daemon_generation=1)
    row = NS(**dict(fields, **change))
    intent = NS(agent='omp', binding=dict(project_id='proj', pane='%1', socket='/sock', daemon=1))
    assert w._probing(row, 'omp', intent) is (change == {})
    assert not w._probing(row, 'other', intent)


# --- the exact session of a first launch --------------------------------------------------------

@pytest.mark.parametrize('target,reason', [
    (None, 'history_without_checkpoint'), (dict(session_id='native', session_path='/elsewhere'), 'resume_mismatch'),
    (dict(session_id='switched', session_path='/example'), 'resume_mismatch')])
def test_the_session_a_first_launch_opened_must_match_its_target_in_id_and_path(target, reason):
    with pytest.raises(w.Blocked, match=reason):
        w.verify_cold_wake_target(probe(), target)


def test_a_fresh_launch_and_an_exactly_restored_one_pass_the_shared_target_check():
    assert w.verify_cold_wake_target(probe(), {}) is None
    assert w.verify_cold_wake_target(probe(), EXACT) is None


@pytest.mark.parametrize('bound,allowed,expected', [
    ((None, True), {}, {}), ((None, True), None, None), ((None, True), EXACT, 'resume_mismatch'),
    (('/example', True), EXACT, EXACT), (('/example', True), dict(EXACT, session_path='/elsewhere'), 'resume_mismatch'),
    (('/example', True), {}, 'resume_mismatch'), (('/example', True), None, 'resume_mismatch')])
def test_a_first_launch_opens_only_what_its_own_command_and_its_binding_agree_on(bound, allowed, expected):
    b = NS(bound=lambda: bound, first_launch=lambda: allowed)
    if isinstance(expected, str):
        with pytest.raises(w.Blocked, match=expected):
            w.Binding.cold_launch(b)
    else:
        assert w.Binding.cold_launch(b) == expected


def test_a_childless_launch_is_proven_by_its_sidecar_or_by_the_worker_itself():
    assert w._childless(NS(ondemand=True), dict(phase='waking'))
    assert w._childless(NS(implicit_cold=True), dict(phase='waking'))
    assert w._childless(NS(), dict(phase='cold'))  # a recovery's childless replacement, in any mode
    assert w._childless(NS(bound=lambda: (None, True)), dict(phase='waking'))
    assert not w._childless(NS(bound=lambda: ('/example', False)), dict(phase='waking'))


def test_a_waking_pane_no_demand_waits_for_is_published_only_on_the_exact_session_its_launch_bound(fixture, monkeypatch):
    f = fixture
    monkeypatch.setattr(f.slot, 'guard', lambda *args: None)
    monkeypatch.setattr(w.resolve_stores(f.d).mailbox, 'load', lambda name: NS(
        queue_depth=0, pending_reply_count=0, active_inbound_event_id=None, head_inbound_event_id=None))
    f.binding.rt = replace(f.rt, dispatch_idle_since='2026-01-01T00:00:00+00:00')
    f.binding.ondemand = True
    f.status.update(phase='waking')
    target = [dict(EXACT, session_path='/elsewhere')]
    f.binding.cold_launch = lambda: target[0]
    f.slot.observe(IDLE)
    assert f.calls == ['status'] and f.slot.ready is None
    assert f.slot.summary == dict(residency_state='unknown', residency_reason='resume_mismatch')
    target[0] = EXACT
    f.calls.clear()
    f.slot.observe(IDLE)
    assert f.calls == ['status', 'publish'] and f.slot.ready is None
    assert f.slot.summary == dict(residency_state='resident', residency_reason=None)


def test_the_resident_shown_is_the_one_this_observation_proved(fixture, monkeypatch):
    f = fixture

    def refuse(*args):
        raise w.Blocked('dispatch_blocked')

    def unbound(dispatcher, name):
        raise w.Blocked('pane_conflict')

    def silent(op, **fields):
        raise ConnectionError(op)

    monkeypatch.setattr(f.slot, 'guard', lambda *args: None)
    f.slot._phase('resident')
    f.status['probe']['editor_busy'] = True
    f.slot.observe(IDLE)
    # The bound worker answered its own child, draft and all: that genuine refusal keeps the resident.
    assert f.slot.summary == dict(residency_state='resident', residency_reason='draft_pending')
    f.status.update(probe())
    monkeypatch.setattr(f.binding, 'call', silent)
    f.slot._phase('resident')
    f.slot.observe(IDLE)
    # A worker that does not answer is no resident, though the slot last showed one.
    assert f.slot.summary == dict(residency_state='unknown', residency_reason='ConnectionError')
    f.slot._phase('resident')
    monkeypatch.setattr(w, 'Binding', unbound)
    f.slot.observe(IDLE)
    assert f.slot.summary == dict(residency_state='unknown', residency_reason='pane_conflict')
    f.slot._phase('resident')
    monkeypatch.setattr(w, 'Binding', lambda dispatcher, name: f.binding)
    monkeypatch.setattr(f.slot, 'guard', refuse)
    f.slot.observe(IDLE)
    # The gate alone asks the pane nothing, so it disproves nothing.
    assert f.slot.summary == dict(residency_state='resident', residency_reason='dispatch_blocked')
