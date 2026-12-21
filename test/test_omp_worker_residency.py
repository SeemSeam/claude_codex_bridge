from dataclasses import replace
import json
import os
import select
import socket
import subprocess
import sys
import time
from types import SimpleNamespace as NS
import threading

import pytest

from agents.models import AgentState
from ccbd.services.dispatcher_runtime.residency_runtime import workers as w
from ccbd.services.dispatcher_runtime.residency_runtime.models import ResidencyReason
from provider_backends.omp.worker import enabled
from provider_backends.omp import worker as worker_module
from test_ccbd_residency import _dispatcher, _ask
from test_residency_omp_modes import COMMAND, _worker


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
def fixture(tmp_path, monkeypatch):
    d, ctx = _dispatcher(tmp_path / 'fixture', 'omp')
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
    binding = NS(identity={'launch':'launch'}, call=call, checkpoint=lambda p: cp, rt=rt)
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


# --- pane status ------------------------------------------------------------------------------

BEFORE = dict(pid=4242, runtime_instance_id='instance', session_id='native', session_path='/example', leaf_id='leaf',
              branch_generation=0, activity_epoch=1)
CHECKPOINT = dict(session_id='native', session_path='/example', leaf_id='leaf')


class Pane:
    """A recorder standing in for the shared status renderer."""
    enabled = True

    def __init__(self, *args):
        self.args, self.updates = args, []

    def update(self, phase, **fields):
        self.updates.append((phase, fields))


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


@pytest.mark.parametrize('release,phase,saved', [('probe', 'resident', None), ('exit', 'hibernated', True)])
def test_unfinished_sleep_keeps_the_pane_on_quiescing_until_an_authenticated_step_settles_it(
        tmp_path, monkeypatch, release, phase, saved):
    worker = _worker(tmp_path, monkeypatch, cold=False)
    worker.pane = Pane()

    def never(timeout):
        raise subprocess.TimeoutExpired('omp', timeout)

    def native(operation, **fields):
        return dict(state='exiting' if operation == 'residency_exit' else 'idle', pid=4242,
                    runtime_instance_id='instance', session_id='native')

    def exited():
        worker.child = NS(pid=4242, poll=lambda: 0)

    worker.child = NS(pid=4242, poll=lambda: None, wait=never)
    monkeypatch.setattr(worker, 'native', native)
    later = dict(operation='status') if release == 'probe' else exited
    _serve(worker, [dict(operation='sleep', before=BEFORE, born=7, checkpoint=CHECKPOINT), later])
    # The phase is shown before the blocking exit, stays while the child lives, and only
    # the daemon's idle probe or the child's own end moves it on. No busy or outcome is ever claimed.
    assert worker.pane.updates == [
        ('resident', dict(saved=None)), ('quiescing', dict(saved=True)), ('quiescing', dict(saved=True)),
        (phase, dict(saved=saved))]


@pytest.mark.parametrize('phase,held,resume,shown', [('cold', None, False, False), ('cold', None, True, None),
    ('waking', None, False, False), ('waking', dict(CHECKPOINT), False, True), ('resident', None, False, None),
    ('quiescing', dict(CHECKPOINT), False, True), ('hibernated', dict(CHECKPOINT), False, True)])
def test_pane_learn_only_the_phase_and_the_checkpoint_the_worker_holds(tmp_path, monkeypatch, phase, held, resume, shown):
    worker = _worker(tmp_path, monkeypatch, command=COMMAND if resume else COMMAND[:3])
    worker.pane = Pane()
    worker.phase, worker.saved = phase, held
    worker.show()
    assert worker.pane.updates == [(phase, dict(saved=shown))]


@pytest.mark.parametrize('tty,term,rendered', [(False, 'tmux-256color', False), (True, 'dumb', False), (True, None, False),
                                               (True, 'tmux-256color', True)])
def test_status_line_replaces_the_banner_only_on_a_capable_pane_terminal(monkeypatch, tty, term, rendered):
    monkeypatch.setitem(sys.modules, 'provider_backends.residency.pane', NS(WorkerPane=Pane))
    out = NS(isatty=lambda: tty, lines=[], flush=lambda: None)
    out.write = out.lines.append
    monkeypatch.setattr(sys, 'stdout', out)
    if term is None:
        monkeypatch.delenv('TERM', raising=False)
    else:
        monkeypatch.setenv('TERM', term)
    pane = worker_module.status_pane('alpha', 'ondemand')
    assert out.lines == ([] if rendered else [worker_module.BANNER, '\n'])
    assert pane.args == ('alpha', 'omp', 'ondemand') if rendered else pane is None


def test_a_pane_terminal_the_renderer_cannot_draw_on_gets_the_banner(monkeypatch):
    class Disabled:
        enabled = False

        def __init__(self, *args):
            pass

    monkeypatch.setitem(sys.modules, 'provider_backends.residency.pane', NS(WorkerPane=Disabled))
    out = NS(isatty=lambda: True, lines=[], flush=lambda: None)
    out.write = out.lines.append
    monkeypatch.setattr(sys, 'stdout', out)
    monkeypatch.setenv('TERM', 'tmux-256color')
    assert worker_module.status_pane('alpha', 'auto') is None
    assert out.lines == [worker_module.BANNER, '\n']


@pytest.mark.skipif(sys.platform != 'linux', reason='dedicated OMP workers run on Linux only')
@pytest.mark.parametrize('flag,mode', [('--ondemand', 'ondemand'), ('--cold', 'auto')])
@pytest.mark.parametrize('tty', [False, True])
def test_isolated_worker_serves_with_a_banner_or_the_repo_lib_status_renderer(tmp_path, tty, flag, mode):
    """``python -I worker.py``: a pipe gets the banner, a pane terminal the renderer loaded through the fixed lib
    path, headed by the launch's own mode: ``--cold`` is the childless start of an ``auto`` Agent."""
    import fcntl
    import pty
    import struct
    import termios
    lease = tmp_path / 'lease'
    lease.write_text(json.dumps(dict(ccbd_pid=os.getpid(), mount_state='mounted', generation=3, project_id='proj')),
                     encoding='utf-8')
    # The C locale puts Python in UTF-8 mode: the one encoding the renderer can draw its labels in.
    env = {key: value for key, value in os.environ.items() if not key.startswith('CCB_')}
    env.update(LC_ALL='C', CCB_OMP_COMPOSER_SOCKET=str(tmp_path / 'editor.sock'), CCB_CALLER_ACTOR='alpha',
               CCB_SESSION_ID='launch', TERM='tmux-256color')
    master, slave = pty.openpty() if tty else (None, None)
    if tty:
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack('HHHH', 40, 120, 0, 0))
    proc = subprocess.Popen([sys.executable, '-I', worker_module.__file__, str(lease), 'digest', flag, 'true'],
                            stdout=slave or subprocess.PIPE, stderr=subprocess.PIPE, env=env, cwd=tmp_path)
    if tty:
        os.close(slave)
    try:
        if not tty:
            assert select.select([proc.stdout], [], [], 10)[0], 'no banner'
            assert proc.stdout.readline() == (worker_module.BANNER + '\n').encode()
        control, deadline = str(tmp_path / 'editor.worker' / 'control'), time.monotonic() + 10
        while True:
            conn = socket.socket(socket.AF_UNIX)
            try:
                conn.connect(control)
                break
            except OSError:
                conn.close()
                assert proc.poll() is None, proc.stderr.read().decode()
                assert time.monotonic() < deadline, 'worker never listened'
                time.sleep(0.05)
        with conn:
            conn.settimeout(10)
            worker_module.send(conn, dict(operation='status', actor='alpha', launch='launch', signature='digest',
                                          generation=3, project_id='proj', cwd=str(tmp_path)))
            assert worker_module.receive(conn) == dict(phase='cold', child=None, born=None)
            if tty:
                # The pane is headed by the mode the launch runs, not by the flag that started it childless.
                heading, frame, deadline = f'alpha · omp · {mode}'.encode(), b'', time.monotonic() + 10
                while heading not in frame and time.monotonic() < deadline:
                    assert select.select([master], [], [], 10)[0], 'no frame'
                    frame += os.read(master, 65536)
                assert heading in frame, frame
    finally:
        proc.terminate()
        proc.wait(timeout=10)
        if tty:
            os.close(master)
