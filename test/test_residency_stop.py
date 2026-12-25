"""Every path that destroys an agent pane settles a worker first, or leaves it untouched.

Registry IDLE is no evidence for a worker (the residency supervisor or the
dedicated OMP pane): only its own authenticated answer says whether its native
session is still processing. Reload replace and unload, a manual restart and a
graceful stop all go through the same gate; a forced stop and ordinary panes
are unchanged.
"""
from __future__ import annotations

from dataclasses import replace
import json
import threading
from types import SimpleNamespace as NS

import pytest

from agents.models import AgentState
from ccbd import worker_lifecycle as wl
from ccbd.api_models import JobRecord, JobStatus
from ccbd.app_runtime import lifecycle
from ccbd.handlers import build_shutdown_handler, project_restart
from ccbd.reload_drain import DrainQueueStore
from ccbd.reload_runtime_replace import pre_namespace_replace_blocker
from ccbd.reload_runtime_unload import pre_namespace_unload_blocker, run_removed_agent_unloads
from ccbd.services.dispatcher_runtime.residency_runtime import managed as m
from ccbd.services.dispatcher_runtime.residency_runtime import workers as w
from ccbd.services.lifecycle import CcbdLifecycleStore, build_lifecycle
from ccbd.services.mount import MountManager
from ccbd.services.ownership import OwnershipGuard
from ccbd.stop_flow_runtime import service as stop_service
from provider_backends.residency import transport
from provider_core.pathing import session_filename_for_agent
from storage.atomic import atomic_write_json
from test_ccbd_residency import _NOW, _ask, _dispatcher
from test_omp_worker_residency import probe
from test_residency_managed import CP, POLICY, _process, _rest, _status

BUSY = dict(idle=False, reason='native_tool')
SOCKET = '/run/ccb-test/tmux.sock'
PANE_QUERY = ['tmux', '-S', SOCKET, 'list-panes', '-a', '-F', '#{pane_id}|#{pane_dead}|#{@ccb_agent}|#{@ccb_session_id}']
NO_SERVER = 'no server running on ' + SOCKET


class Supervisor:
    """A non-OMP worker answering per the wire contract; every control operation is recorded."""

    pid, born = 777, 444

    def __init__(self, status):
        self.status, self.identity, self.calls = status, {'launch': 'launch'}, []
        self.refused = None

    def call(self, op, *, commit=None, **fields):
        self.calls.append((op, fields))
        if op == 'status':
            return self.status
        assert op == 'sleep', op
        if self.refused:
            raise transport.Refused(self.refused)
        self.status = dict(phase='hibernated', child=None, born=None, probe=_rest('hibernated', fields['checkpoint']),
                           checkpoint=fields['checkpoint'], detail='')
        return self.status

    def ops(self):
        return [op for op, _ in self.calls]


def _sidecar_path(f):
    return f.layout.ccb_dir / session_filename_for_agent(f.agent, f.agent)


def _sidecar(f, **fields):
    """Add ``fields`` to the launch record of the agent's pane."""
    path = _sidecar_path(f)
    path.parent.mkdir(parents=True, exist_ok=True)
    record = json.loads(path.read_text(encoding='utf-8')) if path.exists() else dict(ccb_session_id='l1')
    path.write_text(json.dumps(dict(record, **fields)), encoding='utf-8')
    return path


def _live_pane(f, monkeypatch):
    """The launch record of a worker pane, and tmux reporting that pane as running."""
    _sidecar(f, pane_id='%1', tmux_socket_path=SOCKET, ccb_worker_mode='auto')
    answered = NS(returncode=0, stdout=f'%1|0|{f.agent}|l1\n', stderr='')
    asked = []

    def run(argv, **kwargs):
        asked.append(argv)
        return answered

    monkeypatch.setattr(wl.subprocess, 'run', run)
    f.answered, f.asked = answered, asked


def _tmux(answered, **fields):
    for name, value in fields.items():
        setattr(answered, name, value)


def _record(f, binding, **fields):
    path = f.layout.agent_dir(f.agent) / 'hibernation.json'
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_json(path, dict(binding=binding, **fields))
    return path


def _unknown(monkeypatch):
    def unknown(dispatcher, name):
        raise w.Blocked('runtime_unknown')

    monkeypatch.setattr(m, 'Binding', unknown)


@pytest.fixture
def fx(tmp_path, monkeypatch):
    """One agent run by a residency supervisor in ``auto`` mode, its pane running."""
    d, ctx = _dispatcher(tmp_path / 'project', 'claude')
    d._residency.close()
    d._config.agents['claude'] = replace(d._config.agents['claude'], env={'CCB_RESIDENCY': 'auto'})
    monkeypatch.setattr(m, '_policy', lambda: POLICY)
    monkeypatch.setattr(transport, 'process', _process)
    worker = Supervisor(_status())
    monkeypatch.setattr(m, 'Binding', lambda dispatcher, name: worker)
    f = NS(d=d, ctx=ctx, worker=worker, layout=d._layout, agent='claude')
    _live_pane(f, monkeypatch)
    yield f
    d._residency.close()


@pytest.fixture
def omp(tmp_path, monkeypatch):
    """One agent run by the dedicated OMP pane."""
    d, ctx = _dispatcher(tmp_path / 'omp', 'omp')
    d._residency.close()
    d._config.agents['omp'] = replace(d._config.agents['omp'], env={'CCB_RESIDENCY': 'auto'})
    if not w.selected(d, 'omp'):
        pytest.skip('dedicated OMP workers run on Linux only')
    checkpoint = dict(session_id='native', session_path='/example', leaf_id='leaf')
    worker = NS(status=probe(), calls=[], pid=777, born=444, identity={'launch': 'launch'}, keeps_child=False)
    worker.checkpoint = lambda probe_state: checkpoint

    def call(op, *, commit=None, **fields):
        worker.calls.append((op, fields))
        if op == 'status':
            return worker.status
        assert op == 'sleep', op
        if not worker.keeps_child:
            worker.status = dict(phase='hibernated', child=10, born=555)
        return dict(phase='hibernated')

    worker.call = call
    monkeypatch.setattr(w, 'Binding', lambda dispatcher, name: worker)
    f = NS(d=d, ctx=ctx, worker=worker, layout=d._layout, agent='omp', checkpoint=checkpoint)
    _live_pane(f, monkeypatch)
    yield f
    d._residency.close()


def _restart_app(f, monkeypatch, started):
    """The handler's view of the project: one pane to relaunch, and the supervisor start call recorded."""
    monkeypatch.setattr(project_restart, '_load_agent_provider_session',
                        lambda app, agent_name, runtime: NS(data=None, pane_id='%1'))

    def start(**kwargs):
        started.append(kwargs)
        return NS(agent_results=(NS(agent_name='claude', action='relaunched', health='healthy'),))

    return NS(config=f.d._config, registry=f.d._registry, dispatcher=f.d, runtime_supervisor=NS(start=start),
              start_maintenance_lock=threading.Lock(), project_namespace=NS(load=lambda: NS()))


def _stop(f, monkeypatch, *, force, agents=None):
    destroyed, cleaned, terminated = [], [], []

    class Namespace:
        def destroy(self, **kwargs):
            destroyed.append(kwargs)

    def terminate(**kwargs):
        terminated.append(kwargs['pid_candidates'])

    monkeypatch.setattr(stop_service, 'terminate_runtime_pids', terminate)
    for agent_name in agents or (f.agent,):
        f.layout.agent_dir(agent_name).mkdir(parents=True, exist_ok=True)
    execution = stop_service.stop_all_project(
        project_root=f.layout.project_root,
        project_id=f.ctx.project_id,
        paths=f.layout,
        registry=f.d._registry,
        project_namespace=Namespace(),
        clock=lambda: '2026-12-16T00:00:00Z',
        force=force,
        cleanup_project_tmux_orphans_by_socket_fn=lambda **kwargs: cleaned.append(kwargs) or (),
        tmux_cleanup_history_store_cls=lambda paths: NS(append=lambda event: None),
    )
    return execution, destroyed, cleaned, terminated


def _ordinary(fx):
    """The agent as an ordinary pane: no worker policy, no worker in its launch record."""
    fx.d._config.agents['claude'] = replace(fx.d._config.agents['claude'], env={'CCB_RESIDENCY': 'always'})
    record = json.loads(_sidecar_path(fx).read_text(encoding='utf-8'))
    for key in wl.WORKER_RECORD_KEYS:
        record.pop(key, None)
    _sidecar_path(fx).write_text(json.dumps(record), encoding='utf-8')


# --- settle: the residency supervisor ---------------------------------------------------------


def test_settle_hibernates_an_idle_resident_on_its_sealed_checkpoint(fx):
    settled = wl.settle(fx.d, 'claude')
    assert fx.worker.ops() == ['status', 'sleep', 'status']
    assert fx.worker.calls[1][1] == dict(before=_status()['probe'], born=555, checkpoint=CP)
    assert (settled.kind, settled.phase, settled.hibernated) == ('managed', 'hibernated', True)
    assert settled.checkpoint == CP and (settled.supervisor, settled.supervisor_born) == (777, 444)


@pytest.mark.parametrize('reason', ['native_tool', 'background_work', 'model_busy'])
def test_settle_refuses_a_resident_that_still_processes(fx, reason):
    fx.worker.status = _status(idle=False, reason=reason)
    with pytest.raises(wl.WorkerBusy) as refused:
        wl.settle(fx.d, 'claude')
    assert refused.value.reason == reason
    assert fx.worker.ops() == ['status']  # asked, never told to close


def test_settle_refuses_a_resident_whose_history_is_not_durable(fx):
    fx.worker.status = _status(cp=None)
    with pytest.raises(wl.WorkerBusy, match='not_durable'):
        wl.settle(fx.d, 'claude')
    assert fx.worker.ops() == ['status']


def test_settle_refuses_a_child_a_wake_is_still_restoring(fx):
    fx.worker.status = _status('waking')
    with pytest.raises(wl.WorkerBusy, match='waking'):
        wl.settle(fx.d, 'claude')
    assert fx.worker.ops() == ['status']


def test_settle_refuses_a_sleep_the_supervisor_declines(fx):
    fx.worker.refused = 'task_unacked'
    with pytest.raises(wl.WorkerBusy) as refused:
        wl.settle(fx.d, 'claude')
    assert refused.value.reason == 'task_unacked'
    assert fx.worker.ops() == ['status', 'sleep']


@pytest.mark.parametrize('phase', ['cold', 'hibernated', 'blocked'])
def test_settle_accepts_a_worker_that_holds_no_child(fx, phase):
    fx.worker.status = _status(phase)
    settled = wl.settle(fx.d, 'claude')
    assert (settled.phase, settled.hibernated) == (phase, False)
    assert fx.worker.ops() == ['status']


def test_settle_drops_the_daemon_record_of_the_binding_whose_pane_goes_away(fx):
    record = _record(fx, fx.worker.identity, phase='hibernated', checkpoint=CP, previous='old')
    fx.worker.status = _status('hibernated')
    settled = wl.settle(fx.d, 'claude')
    assert not record.exists()
    assert settled.phase == 'hibernated' and settled.checkpoint == CP


def test_settle_never_bypasses_the_record_of_another_binding(fx):
    record = _record(fx, {'launch': 'earlier'}, phase='hibernated', checkpoint=CP)
    fx.worker.status = _status('hibernated')
    with pytest.raises(wl.WorkerBusy, match='checkpoint_owner_changed'):
        wl.settle(fx.d, 'claude')
    assert json.loads(record.read_text(encoding='utf-8'))['binding'] == {'launch': 'earlier'}


def test_settle_leaves_an_ordinary_pane_to_the_generic_gates(fx):
    _ordinary(fx)
    assert wl.owned(fx.d, 'claude') is False
    assert wl.settle(fx.d, 'claude') is None
    assert fx.worker.ops() == [] and fx.asked == []


def test_a_worker_launch_the_policy_no_longer_selects_is_still_owned_and_refused(fx, monkeypatch):
    _ordinary(fx)
    _sidecar(fx, ccb_worker_mode='auto')  # the pane was launched as a worker and still is one
    _unknown(monkeypatch)
    assert wl.owned(fx.d, 'claude') is True
    with pytest.raises(wl.WorkerBusy, match='runtime_unknown'):
        wl.settle(fx.d, 'claude')


# --- a worker is gone only when tmux says so ---------------------------------------------------


@pytest.mark.parametrize('answer,expected', [
    (dict(returncode=0, stdout='%1|0|claude|l1\n'), False),  # running
    (dict(returncode=0, stdout='%1|0||\n'), False),  # running without identity: proven nothing
    (dict(returncode=0, stdout='%1|1|claude|l1\n'), True),  # dead
    (dict(returncode=0, stdout='%2|0|beta|l9\n'), True),  # listed without it
    (dict(returncode=0, stdout=''), True),  # a server with no pane at all
    (dict(returncode=1, stderr=NO_SERVER), True),
    (dict(returncode=1, stderr='error connecting to ' + SOCKET + ': No such file or directory'), True),
    (dict(returncode=1, stderr='error connecting to ' + SOCKET + ': Permission denied'), False),
    (dict(returncode=1, stderr="can't find pane: %1"), False),  # a failed command is not a listing
    (dict(returncode=0, stdout='%1|0|claude\n'), False),  # not the listing that was asked for
    (dict(returncode=0, stdout='garbage'), False),
    (dict(returncode=0, stdout='%1|maybe|claude|l1\n'), False),
    (dict(returncode=0, stdout='%1|0|claude|l1\n', stderr=''), False),
])
def test_pane_is_gone_only_for_a_listing_without_it_a_dead_pane_or_no_server(monkeypatch, answer, expected):
    asked = []

    def run(argv, **kwargs):
        asked.append(argv)
        return NS(**{'returncode': 0, 'stdout': '', 'stderr': '', **answer})

    monkeypatch.setattr(wl.subprocess, 'run', run)
    assert wl._pane_gone(SOCKET, '%1') is expected
    assert asked == [PANE_QUERY]


def test_a_missing_tmux_or_a_pane_without_an_address_is_never_gone(monkeypatch):
    def missing(argv, **kwargs):
        raise FileNotFoundError('tmux')

    monkeypatch.setattr(wl.subprocess, 'run', missing)
    assert wl._pane_gone(SOCKET, '%1') is False
    monkeypatch.setattr(wl.subprocess, 'run', lambda argv, **kwargs: NS(returncode=0, stdout='', stderr=''))
    assert wl._pane_gone('ccb-tmux', '%1') is False  # a relative socket names no server
    assert wl._pane_gone(SOCKET, '1') is False


def test_only_tmux_proves_a_worker_gone(fx, monkeypatch):
    _unknown(monkeypatch)
    for not_gone in (dict(returncode=1, stderr="can't find pane: %1"),
                     dict(returncode=0, stdout='garbage', stderr=''),
                     dict(returncode=0, stdout='%1|0||\n', stderr='')):
        _tmux(fx.answered, **not_gone)
        with pytest.raises(wl.WorkerBusy, match='runtime_unknown'):
            wl.settle(fx.d, 'claude')
    for gone in (dict(returncode=1, stdout='', stderr=NO_SERVER),
                 dict(returncode=0, stdout='%2|0|beta|l9\n', stderr=''),
                 dict(returncode=0, stdout='%1|1|claude|l1\n', stderr='')):
        _tmux(fx.answered, **gone)
        assert wl.settle(fx.d, 'claude') is None
    assert fx.asked == [PANE_QUERY] * 6


def test_a_live_pane_of_another_agent_does_not_keep_a_stale_worker(fx, monkeypatch):
    _unknown(monkeypatch)
    _tmux(fx.answered, stdout='%1|0|beta|l9\n')
    assert wl.settle(fx.d, 'claude') is None


def test_a_deleted_launch_record_does_not_prove_a_running_worker_gone(fx, monkeypatch):
    _unknown(monkeypatch)
    rt = fx.d._registry.get('claude')
    fx.d._registry.upsert_authority(replace(rt, pane_id='%1', tmux_socket_path=SOCKET))
    _sidecar_path(fx).unlink()
    with pytest.raises(wl.WorkerBusy, match='runtime_unknown'):
        wl.settle(fx.d, 'claude')
    assert fx.asked == [PANE_QUERY]


def test_a_worker_record_without_a_pane_address_releases_nothing(fx, monkeypatch):
    _unknown(monkeypatch)
    _sidecar_path(fx).write_text(json.dumps(dict(ccb_session_id='l1', ccb_worker_mode='auto')), encoding='utf-8')
    with pytest.raises(wl.WorkerBusy, match='runtime_unknown'):
        wl.settle(fx.d, 'claude')
    assert fx.asked == []


@pytest.mark.parametrize('socket', ['ccb-tmux', '/run/ccb-test/other.sock'])
def test_a_socket_the_records_do_not_agree_on_proves_nothing(fx, monkeypatch, socket):
    _unknown(monkeypatch)
    rt = fx.d._registry.get('claude')
    fx.d._registry.upsert_authority(replace(rt, pane_id='%1', tmux_socket_path=socket))
    _tmux(fx.answered, returncode=1, stdout='', stderr=NO_SERVER)
    with pytest.raises(wl.WorkerBusy, match='runtime_unknown'):
        wl.settle(fx.d, 'claude')
    assert fx.asked == []


def test_no_launch_record_and_no_pane_named_is_no_worker(fx, monkeypatch):
    _unknown(monkeypatch)
    _sidecar_path(fx).unlink()
    assert wl.settle(fx.d, 'claude') is None and fx.asked == []


def test_an_ordinary_launch_record_is_no_worker_whatever_it_names(fx, monkeypatch):
    _ordinary(fx)
    fx.d._config.agents['claude'] = replace(fx.d._config.agents['claude'], env={'CCB_RESIDENCY': 'auto'})
    _unknown(monkeypatch)
    assert wl.settle(fx.d, 'claude') is None and fx.asked == []


# --- a start's own placeholder replaces the id of a retired worker -----------------------------


def _retired(f, monkeypatch, *, omp=False, **fields):
    """The agent as a graceful stop left it: stopped and unbound, no checkpoint record, its worker's
    launch record kept; a new tmux server lists a live pane of the agent's, with no launch, where
    that record points."""
    f.d._registry.upsert_authority(replace(
        f.d._registry.get(f.agent), state=AgentState.STOPPED, desired_state='stopped', pane_id=None,
        active_pane_id=None, tmux_socket_path=None, tmux_socket_name=None, runtime_ref=None, session_ref=None,
        session_file=None, runtime_pid=None, pid=None, runtime_root=None))
    _sidecar(f, **{**dict(agent_name=f.agent, provider=f.agent, ccb_project_id=f.ctx.project_id, ccb_session_id='l1'),
                    **fields})
    _unknown(monkeypatch)
    if omp:
        def unknown(dispatcher, name):
            raise w.Blocked('runtime_unknown')

        monkeypatch.setattr(w, 'Binding', unknown)
    _tmux(f.answered, stdout=f'%1|0|{f.agent}|\n')


def _proof(answer=True):
    asked = []

    def placeholder(socket, pane):
        asked.append((socket, pane))
        return answer

    return placeholder, asked


def _replaced(f, proof):
    """What a launch over the agent's pane came to behind ``proof``; the launch itself only fails the test."""
    return wl.launch_past_worker(f.d, f.agent, lambda: pytest.fail('the pane was replaced'), placeholder=proof)


def test_the_pane_id_of_a_retired_worker_on_a_new_servers_pane_still_refuses(fx, monkeypatch):
    """A launch record outlives a graceful stop, and a new server numbers its panes from the start
    again: nothing but the start's own proof tells its agent pane from the worker's."""
    _retired(fx, monkeypatch, ccb_worker_signature='signature')
    launched = []
    for placeholder in (None, _proof(False)[0]):
        with pytest.raises(wl.WorkerUnproven, match='runtime_unknown'):
            wl.launch_past_worker(fx.d, 'claude', lambda: launched.append(True), placeholder=placeholder)
    assert launched == [] and fx.worker.ops() == []


def test_a_start_launches_over_the_id_of_a_retired_worker_once_it_proves_the_pane_its_own(fx, monkeypatch):
    _retired(fx, monkeypatch, ccb_worker_signature='signature')
    proof, asked = _proof()

    assert wl.launch_past_worker(fx.d, 'claude', lambda: 'launched', placeholder=proof) == 'launched'
    assert asked == [(SOCKET, '%1')]  # what the launch record names, asked at the launch itself
    assert fx.worker.ops() == []  # a worker that is not proven is asked nothing


def test_an_omp_retired_worker_is_replaced_on_the_starts_placeholder_too(omp, monkeypatch):
    _retired(omp, monkeypatch, omp=True, omp_worker_signature='signature', omp_worker_mode='auto')
    proof, asked = _proof()

    assert wl.launch_past_worker(omp.d, 'omp', lambda: 'launched', placeholder=proof) == 'launched'
    assert asked == [(SOCKET, '%1')]


@pytest.mark.parametrize('bound', [
    dict(state=AgentState.IDLE, desired_state='mounted'),  # not stopped at all
    dict(state=AgentState.STOPPED, desired_state='running'),  # stopped by a crash, not a graceful stop
    dict(state=AgentState.STOPPED, desired_state='stopped', pane_id='%1', runtime_ref='tmux:%1'),  # still bound
])
def test_a_worker_of_an_agent_that_is_not_stopped_and_unbound_is_never_replaced(fx, monkeypatch, bound):
    _retired(fx, monkeypatch, ccb_worker_signature='signature')
    fx.d._registry.upsert_authority(replace(fx.d._registry.get('claude'), **bound))
    proof, asked = _proof()

    with pytest.raises(wl.WorkerUnproven, match='runtime_unknown'):
        _replaced(fx, proof)
    assert asked == []


@pytest.mark.parametrize('kept', ['a record', 'an unreadable record', 'a broken symlink'])
def test_a_retired_worker_whose_checkpoint_record_is_kept_is_not_replaced(fx, monkeypatch, kept):
    _retired(fx, monkeypatch, ccb_worker_signature='signature')
    path = fx.layout.agent_dir('claude') / 'hibernation.json'
    if kept == 'a record':
        _record(fx, {'launch': 'l1'}, phase='hibernated', checkpoint=CP)
    elif kept == 'an unreadable record':
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('not a record', encoding='utf-8')
    else:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.symlink_to('/nowhere/hibernation.json')
    proof, asked = _proof()

    with pytest.raises(wl.WorkerUnproven, match='runtime_unknown'):
        _replaced(fx, proof)
    assert asked == []


@pytest.mark.parametrize('fields', [
    dict(ccb_worker_signature='signature', ccb_project_id='another-project'),
    dict(ccb_worker_signature='signature', agent_name='beta'),
    dict(ccb_worker_signature='signature', ccb_session_id=''),
    dict(ccb_worker_signature='signature', active=False),
    dict(ccb_worker_mode='auto'),  # nothing vouches that a worker was launched
    dict(ccb_worker_signature='signature', tmux_socket_path='ccb-tmux'),  # no address a server is proven by
])
def test_only_this_projects_own_worker_launch_record_is_replaced_on_a_proof(fx, monkeypatch, fields):
    _retired(fx, monkeypatch, **fields)
    proof, asked = _proof()

    with pytest.raises(wl.WorkerUnproven, match='runtime_unknown'):
        _replaced(fx, proof)
    assert asked == []


def test_a_retired_worker_whose_launch_record_is_gone_needs_no_proof(fx, monkeypatch):
    _retired(fx, monkeypatch, ccb_worker_signature='signature')
    _sidecar_path(fx).unlink()
    proof, asked = _proof(False)

    assert wl.launch_past_worker(fx.d, 'claude', lambda: 'launched', placeholder=proof) == 'launched'
    assert asked == []


def test_a_proof_is_asked_neither_for_a_settled_worker_nor_for_a_pane_tmux_no_longer_lists(fx, monkeypatch):
    proof, asked = _proof(False)

    assert wl.launch_past_worker(fx.d, 'claude', lambda: 'launched', placeholder=proof) == 'launched'
    assert fx.worker.ops() == ['status', 'sleep', 'status', 'status']  # the proven worker settles as before
    _unknown(monkeypatch)
    _tmux(fx.answered, returncode=1, stdout='', stderr=NO_SERVER)
    assert wl.launch_past_worker(fx.d, 'claude', lambda: 'launched', placeholder=proof) == 'launched'
    assert asked == []


def test_a_proof_never_bypasses_a_worker_that_refuses_to_settle(fx, monkeypatch):
    fx.worker.status = _status(**BUSY)
    proof, asked = _proof()

    with pytest.raises(wl.WorkerBusy, match='native_tool') as refused:
        _replaced(fx, proof)
    assert type(refused.value) is wl.WorkerBusy and asked == []


# --- settle: the dedicated OMP pane -----------------------------------------------------------


def test_settle_hibernates_an_idle_omp_worker_and_confirms_its_history(omp):
    settled = wl.settle(omp.d, 'omp')
    assert [op for op, _ in omp.worker.calls] == ['status', 'sleep', 'status']
    assert omp.worker.calls[1][1] == dict(before=probe()['probe'], born=555, checkpoint=omp.checkpoint)
    assert (settled.kind, settled.phase, settled.hibernated) == ('omp', 'hibernated', True)
    assert settled.checkpoint == omp.checkpoint


@pytest.mark.parametrize('fault', ['keeps_child', 'history_changed'])
def test_omp_sleep_that_leaves_a_child_or_moves_history_is_refused(omp, fault):
    if fault == 'keeps_child':
        omp.worker.keeps_child = True
        reason = 'sleep_not_confirmed'
    else:
        answers = iter([omp.checkpoint, dict(omp.checkpoint, leaf_id='moved')])
        omp.worker.checkpoint = lambda probe_state: next(answers)
        reason = 'history_changed'
    with pytest.raises(wl.WorkerBusy, match=reason):
        wl.settle(omp.d, 'omp')


def test_settle_reports_the_omp_worker_that_still_processes(omp):
    omp.worker.status = probe(state='blocked', reason='native_tool')
    with pytest.raises(wl.WorkerBusy) as refused:
        wl.settle(omp.d, 'omp')
    assert refused.value.reason == 'native_tool'
    assert [op for op, _ in omp.worker.calls] == ['status']


def test_settle_keeps_the_checkpoint_a_hibernated_omp_worker_holds_in_its_record(omp):
    omp.worker.status = dict(phase='hibernated', child=10, born=555)
    record = _record(omp, omp.worker.identity, phase='hibernated', checkpoint=omp.checkpoint, previous='old')
    settled = wl.settle(omp.d, 'omp')
    assert (settled.phase, settled.hibernated, settled.checkpoint) == ('hibernated', False, omp.checkpoint)
    assert not record.exists()


# --- manual restart --------------------------------------------------------------------------


def test_manual_restart_of_a_processing_worker_is_blocked_and_replaces_nothing(fx, monkeypatch):
    fx.worker.status = _status(**BUSY)
    started = []
    handler = project_restart.build_project_restart_agent_handler(_restart_app(fx, monkeypatch, started))

    payload = handler({'agent_name': 'claude'})

    assert payload['restart_status'] == 'blocked'
    assert payload['blockers'] == [{'reason': 'worker_not_settled', 'detail': 'native_tool'}]
    assert started == [] and fx.worker.ops() == ['status']


def test_manual_restart_settles_an_idle_worker_and_relaunches_under_the_dispatcher_lock(fx, monkeypatch):
    started, held = [], []
    app = _restart_app(fx, monkeypatch, started)
    lock = fx.d._chain_transition_lock
    inner = app.runtime_supervisor.start

    def start(**kwargs):
        held.append(lock._is_owned())
        return inner(**kwargs)

    app.runtime_supervisor.start = start
    handler = project_restart.build_project_restart_agent_handler(app)

    payload = handler({'agent_name': 'claude'})

    assert payload['restart_status'] == 'ok' and len(started) == 1
    assert held == [True]  # no wake or new head could reach the worker before its pane was replaced
    assert fx.worker.ops() == ['status', 'sleep', 'status', 'status']


def test_manual_restart_of_a_worker_whose_pane_tmux_no_longer_knows_relaunches(fx, monkeypatch):
    _unknown(monkeypatch)
    _tmux(fx.answered, returncode=1, stdout='', stderr=NO_SERVER)
    started = []
    handler = project_restart.build_project_restart_agent_handler(_restart_app(fx, monkeypatch, started))

    payload = handler({'agent_name': 'claude'})

    assert payload['restart_status'] == 'ok' and len(started) == 1


def test_manual_restart_of_a_worker_whose_pane_cannot_be_asked_about_is_blocked(fx, monkeypatch):
    _unknown(monkeypatch)
    _tmux(fx.answered, returncode=1, stdout='', stderr="can't find pane: %1")
    started = []
    handler = project_restart.build_project_restart_agent_handler(_restart_app(fx, monkeypatch, started))

    payload = handler({'agent_name': 'claude'})

    assert payload['restart_status'] == 'blocked' and started == []


def test_manual_restart_with_a_record_of_the_previous_launch_is_blocked(fx, monkeypatch):
    """The stale binding a replacement launch left behind refuses the restart and is kept.

    The record names an earlier launch than the live binding proves, so no
    settlement evidence exists for it: the pane is not replaced, the worker is
    only asked for its status, and the exact stale record stays untouched.
    """
    record = _record(fx, {'launch': 'earlier'}, phase='hibernated', checkpoint=CP)
    started = []
    handler = project_restart.build_project_restart_agent_handler(_restart_app(fx, monkeypatch, started))

    payload = handler({'agent_name': 'claude'})

    assert payload['restart_status'] == 'blocked'
    assert payload['blockers'] == [{'reason': 'worker_not_settled', 'detail': 'checkpoint_owner_changed'}]
    assert started == [] and fx.worker.ops() == ['status']
    assert json.loads(record.read_text(encoding='utf-8'))['binding'] == {'launch': 'earlier'}


def test_manual_restart_releases_the_exact_previous_binding_and_relaunches(fx, monkeypatch):
    """A restart settles the binding its record provably names and releases exactly that record."""
    record = _record(fx, {'launch': 'launch'}, phase='hibernated', checkpoint=CP, previous='old')
    fx.worker.status = _status('hibernated')
    started = []
    handler = project_restart.build_project_restart_agent_handler(_restart_app(fx, monkeypatch, started))

    payload = handler({'agent_name': 'claude'})

    assert payload['restart_status'] == 'ok' and len(started) == 1
    assert not record.exists()
    # The resting worker is only ever asked for its status; no wake or sleep lands on it.
    assert fx.worker.ops() == ['status', 'status']


def test_restart_of_all_panes_skips_a_processing_worker(fx, monkeypatch):
    fx.worker.status = _status(**BUSY)
    started = []
    handler = project_restart.build_project_restart_panes_handler(_restart_app(fx, monkeypatch, started))

    payload, after_response = handler({})
    after_response()

    assert payload['status'] == 'scheduled'
    assert started == [] and fx.worker.ops() == ['status']


# --- reload: replace and unload ---------------------------------------------------------------


def _reload(fx, op):
    store = DrainQueueStore(fx.layout)
    app = NS(dispatcher=fx.d, paths=fx.layout, reload_drain_store=store, reload_drain_clock_s=lambda: 10.0)
    graph = NS(registry=fx.d._registry)
    blocker = pre_namespace_unload_blocker if op == 'remove_agent' else pre_namespace_replace_blocker
    return app, graph, store, {'operations': [{'op': op, 'agent': 'claude'}]}, blocker


@pytest.mark.parametrize('op,kind', [('remove_agent', 'unload'), ('replace_agent', 'replace')])
def test_reload_that_destroys_a_processing_worker_is_blocked_and_drains(fx, op, kind):
    fx.worker.status = _status(**BUSY)
    app, graph, store, plan, blocker = _reload(fx, op)

    blocked = blocker(app, graph, plan)

    assert blocked[:2] == ('worker_not_settled', f'cannot {kind} agent whose worker is not settled: claude (native_tool)')
    record = store.load().active_records_for('claude')[0]
    assert (record.intent.intent_kind, record.status, record.busy) == (kind, 'waiting', True)
    assert fx.worker.ops() == ['status']


def test_reload_unload_settles_an_idle_worker_first_and_retires_its_drain(fx):
    app, graph, store, plan, blocker = _reload(fx, 'remove_agent')

    assert blocker(app, graph, plan) is None
    assert fx.worker.ops() == ['status', 'sleep', 'status']
    assert store.load().blocks_new_work_for('claude') is True  # nothing wakes it before the pane is killed
    result = run_removed_agent_unloads(app, graph, patch_result=NS(removed_agents={'claude': '%1'}, preserved_before={}))

    assert result.status == 'unloaded'
    assert fx.d._registry.get('claude').state is AgentState.STOPPED
    assert store.load().active_records_for('claude') == ()


def test_reload_leaves_ordinary_agents_to_the_generic_gates(fx):
    _ordinary(fx)
    app, graph, store, plan, blocker = _reload(fx, 'replace_agent')
    assert blocker(app, graph, plan) is None
    assert fx.worker.ops() == [] and store.load().records == ()


# --- graceful project stop -------------------------------------------------------------------


def _tmux_runtime(fx):
    rt = fx.d._registry.get('claude')
    fx.d._registry.upsert_authority(replace(rt, runtime_ref='tmux:%1', tmux_socket_name='proj'))


def test_graceful_stop_leaves_a_processing_worker_and_its_tmux_server_alone(fx, monkeypatch):
    _tmux_runtime(fx)
    fx.worker.status = _status(idle=False, reason='background_work')

    execution, destroyed, cleaned, terminated = _stop(fx, monkeypatch, force=False)

    assert execution.summary.state == 'worker_not_settled'
    assert execution.summary.to_record()['unsettled_workers'] == [{'agent_name': 'claude', 'reason': 'background_work'}]
    assert execution.summary.stopped_agents == ()
    assert execution.deferred_actions == () and destroyed == []
    assert cleaned == [] and terminated == []
    assert fx.d._registry.get('claude').state is AgentState.IDLE
    assert 'destroy_namespace:skipped:worker_not_settled' in execution.actions_taken


def test_graceful_stop_settles_an_idle_worker_then_stops_the_project(fx, monkeypatch):
    _tmux_runtime(fx)

    execution, destroyed, cleaned, terminated = _stop(fx, monkeypatch, force=False)

    assert fx.worker.ops() == ['status', 'status', 'sleep', 'status']  # asked, then asked to close
    assert execution.summary.state == 'unmounted' and execution.summary.stopped_agents == ('claude',)
    settled = execution.summary.to_record()['settled_workers']
    assert [(item['agent_name'], item['phase'], item['hibernated']) for item in settled] == [('claude', 'hibernated', True)]
    assert cleaned == [dict(project_id=fx.ctx.project_id, active_panes_by_socket={'proj': ()})]
    assert fx.d._registry.get('claude').state is AgentState.STOPPED
    execution.deferred_actions[0]()
    assert destroyed == [{'reason': 'stop_all', 'force': False}]


def test_forced_stop_is_unchanged_and_asks_no_worker(fx, monkeypatch):
    _tmux_runtime(fx)

    execution, destroyed, cleaned, terminated = _stop(fx, monkeypatch, force=True)

    assert fx.worker.ops() == []
    assert execution.summary.state == 'unmounted' and execution.summary.stopped_agents == ('claude',)
    assert execution.summary.unsettled_workers == () and len(execution.deferred_actions) == 1
    assert cleaned == [dict(project_id=fx.ctx.project_id, active_panes_by_socket={'proj': ()})]
    assert [list(pids) for pids in terminated] == [[101]]


def test_graceful_stop_of_an_ordinary_pane_asks_no_worker(fx, monkeypatch):
    _ordinary(fx)

    execution, destroyed, cleaned, terminated = _stop(fx, monkeypatch, force=False)

    assert fx.worker.ops() == [] and fx.asked == []
    assert execution.summary.state == 'unmounted' and execution.summary.stopped_agents == ('claude',)
    assert execution.summary.settled_workers == ()


def test_graceful_stop_of_a_worker_policy_that_never_launched_stops_normally(fx, monkeypatch):
    _unknown(monkeypatch)
    _sidecar_path(fx).unlink()  # no launch record and no pane named anywhere

    execution, destroyed, cleaned, terminated = _stop(fx, monkeypatch, force=False)

    assert execution.summary.state == 'unmounted' and execution.summary.stopped_agents == ('claude',)
    assert len(execution.deferred_actions) == 1 and fx.asked == []


def test_graceful_stop_keeps_the_app_server_artifacts_of_a_processing_codex_worker(tmp_path, monkeypatch):
    d, ctx = _dispatcher(tmp_path / 'codex', 'codex')
    d._residency.close()
    d._config.agents['codex'] = replace(d._config.agents['codex'], env={'CCB_RESIDENCY': 'auto'})
    monkeypatch.setattr(m, '_policy', lambda: NS(supported=lambda provider: True, mode=lambda spec: 'auto',
                                                 signature=lambda spec: 'sig'))
    monkeypatch.setattr(transport, 'process', _process)
    monkeypatch.setattr(m, 'Binding', lambda dispatcher, name: Supervisor(_status(**BUSY)))
    codex = NS(d=d, ctx=ctx, layout=d._layout, worker=None, agent='codex')
    _live_pane(codex, monkeypatch)
    runtime_dir = d._layout.agent_dir('codex') / 'provider-runtime' / 'codex'
    runtime_dir.mkdir(parents=True)
    (runtime_dir / 'app-server.pid').write_text('4242\n', encoding='utf-8')

    execution, destroyed, cleaned, terminated = _stop(codex, monkeypatch, force=False)

    assert execution.summary.state == 'worker_not_settled'
    assert (runtime_dir / 'app-server.pid').exists()


# --- a graceful stop is all or nothing ---------------------------------------------------------


@pytest.fixture
def team(tmp_path, monkeypatch):
    """Two agents run by residency supervisors, both panes running and the dispatcher's residency open."""
    d, ctx = _dispatcher(tmp_path / 'team', 'claude', 'codex')
    names = ('claude', 'codex')
    for name in names:
        d._config.agents[name] = replace(d._config.agents[name], env={'CCB_RESIDENCY': 'auto'})
    monkeypatch.setattr(m, '_policy', lambda: NS(supported=lambda provider: True, mode=lambda spec: 'auto',
                                                 signature=lambda spec: 'sig-' + spec.name))
    monkeypatch.setattr(transport, 'process', _process)
    d._runtime_state.auto_reply_delivery_on_complete = True  # this daemon delivers replies itself

    workers = {name: Supervisor(_status()) for name in names}
    monkeypatch.setattr(m, 'Binding', lambda dispatcher, name: workers[name])
    answered = NS(returncode=0, stdout='%1|0|claude|l1\n%2|0|codex|l2\n', stderr='')
    monkeypatch.setattr(wl.subprocess, 'run', lambda argv, **kwargs: answered)
    for name, pane, launch in (('claude', '%1', 'l1'), ('codex', '%2', 'l2')):
        path = d._layout.ccb_dir / session_filename_for_agent(name, name)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(dict(ccb_session_id=launch, pane_id=pane, tmux_socket_path=SOCKET, ccb_worker_mode='auto')),
            encoding='utf-8',
        )
    yield NS(d=d, ctx=ctx, workers=workers, layout=d._layout, answered=answered, names=names)
    d._residency.close()


def _gate(team, **kwargs):
    return stop_service.gate_workers(paths=team.layout, registry=team.d._registry, **kwargs)


def _app(team, monkeypatch, *, stop_all):
    """The daemon around the team's dispatcher: a mounted lifecycle, and what a stop would do next."""
    store = CcbdLifecycleStore(team.layout)
    store.save(build_lifecycle(project_id=team.ctx.project_id, occurred_at=_NOW, desired_state='running',
                               phase='mounted', generation=1))
    return NS(project_id=team.ctx.project_id, paths=team.layout, registry=team.d._registry, dispatcher=team.d,
              clock=lambda: _NOW, lifecycle_store=store,
              ownership_guard=OwnershipGuard(team.layout, MountManager(team.layout)),
              runtime_supervisor=NS(stop_all=stop_all))


def _job(team, agent_name, job_id, *statuses):
    """A job's records in the append-only job log, one per status it went through."""
    for status in statuses:
        team.d._job_store.append(
            JobRecord(job_id=job_id, submission_id=None, agent_name=agent_name, provider=agent_name,
                      request=_ask(team.ctx, agent_name, task=job_id), status=status,
                      terminal_decision={'reason': 'ended'} if status not in (JobStatus.RUNNING, JobStatus.QUEUED) else None,
                      cancel_requested_at=None, created_at=_NOW, updated_at=_NOW)
        )


def test_a_graceful_stop_refused_by_a_worker_stops_nothing_of_the_project(team, monkeypatch):
    team.workers['claude'].status = _status(idle=False, reason='task_in_flight')

    def refused(**kwargs):
        raise AssertionError('nothing of the project may be stopped')

    app = _app(team, monkeypatch, stop_all=refused)
    events = []
    monkeypatch.setattr(lifecycle, '_mark_lifecycle_stopping', lambda *args, **kwargs: events.append('stopping'))

    execution, terminated = lifecycle.prepare_project_stop(app, force=False, trigger='stop_all', reason='stop_all')
    lifecycle.finalize_project_stop(app, execution=execution, terminated_jobs=terminated, trigger='stop_all',
                                    forced=False, reason='stop_all', clear_start_policy=True)

    assert execution.summary.to_record()['unsettled_workers'] == [{'agent_name': 'claude', 'reason': 'task_in_flight'}]
    assert events == [] and terminated == ()
    assert 'project_stop_requested' not in vars(app)  # neither its lease nor its socket nor its start policy go
    lifecycle_after = app.lifecycle_store.load()
    assert (lifecycle_after.phase, lifecycle_after.desired_state) == ('mounted', 'running')
    assert team.d._residency.stats()['closed'] is False  # a late answer is still applied
    assert team.d._runtime_state.auto_reply_delivery_on_complete is True
    assert team.workers['codex'].ops() == ['status']  # the other worker was asked, never told to close
    assert all(team.d._registry.get(name).state is AgentState.IDLE for name in team.names)


def test_a_task_the_dispatcher_still_holds_keeps_its_worker_settled_no_more_than_its_answer_says(team):
    # The native session is idle between transitions of a task; the dispatcher's own ledger is not.
    # A task that is merely queued is no worker's yet: the workers settle as before.
    team.d._state.enqueue('claude', 'job-1')
    settled, unsettled = _gate(team, dispatcher=team.d)
    assert unsettled == {} and [worker.agent_name for worker in settled] == ['claude', 'codex']
    team.workers['claude'].calls.clear()

    _job(team, 'claude', 'job-2', JobStatus.RUNNING)  # claimed by the worker, its reply not delivered yet
    team.d._state.mark_active('codex', 'job-3')  # claimed from the queue, not yet in the store as running
    settled, unsettled = _gate(team, dispatcher=team.d)

    assert unsettled == {'claude': 'task_in_flight', 'codex': 'task_in_flight'} and settled == ()
    assert team.workers['claude'].ops() == []  # never asked: the dispatcher's ledger is the proof


def test_nothing_of_any_agent_is_stopped_while_one_worker_processes(team, monkeypatch):
    team.workers['codex'].status = _status(idle=False, reason='task_in_flight')
    records = {name: _record(NS(layout=team.layout, agent=name), team.workers[name].identity) for name in team.names}
    for name in team.names:
        team.layout.agent_dir(name).mkdir(parents=True, exist_ok=True)
        team.layout.agent_helper_path(name).write_text('{}\n', encoding='utf-8')

    execution, destroyed, cleaned, terminated = _stop(team, monkeypatch, force=False, agents=team.names)

    assert execution.summary.state == 'worker_not_settled'
    assert execution.summary.to_record()['unsettled_workers'] == [{'agent_name': 'codex', 'reason': 'task_in_flight'}]
    assert execution.summary.stopped_agents == () and execution.deferred_actions == ()
    assert team.workers['claude'].ops() == ['status'] and team.workers['codex'].ops() == ['status']
    assert destroyed == [] and cleaned == [] and terminated == []
    assert all(team.d._registry.get(name).state is AgentState.IDLE for name in team.names)
    assert all(path.exists() for path in records.values())
    assert all(team.layout.agent_helper_path(name).exists() for name in team.names)


def test_a_worker_that_declines_to_close_keeps_the_record_of_every_worker_that_did(team):
    team.workers['codex'].refused = 'task_unacked'
    records = {name: _record(NS(layout=team.layout, agent=name), team.workers[name].identity) for name in team.names}

    settled, unsettled = _gate(team)

    assert unsettled == {'codex': 'task_unacked'} and settled == ()
    assert team.workers['claude'].ops() == ['status', 'status', 'sleep', 'status']
    assert team.workers['codex'].ops() == ['status', 'status', 'sleep']
    assert all(path.exists() for path in records.values())


def test_an_accepted_graceful_stop_settles_every_worker_before_the_dispatcher_is_stopped(team, monkeypatch):
    events, calls = [], []
    lock = team.d._chain_transition_lock
    for name, worker in team.workers.items():
        def call(op, *, commit=None, answer=worker.call, name=name, **fields):
            events.append(f'{name}:{op}:locked={lock._is_owned()}')
            return answer(op, commit=commit, **fields)

        worker.call = call
    mark_stopping = lifecycle._mark_lifecycle_stopping
    monkeypatch.setattr(lifecycle, '_mark_lifecycle_stopping',
                        lambda *args, **kwargs: events.append(f'stopping:locked={lock._is_owned()}') or mark_stopping(*args, **kwargs))
    close = team.d._residency.close
    monkeypatch.setattr(team.d._residency, 'close', lambda: events.append('residency_closed') or close())
    execution = NS(summary=NS(stopped_agents=team.names, unsettled_workers=(), cleanup_summaries=()), deferred_actions=())
    app = _app(team, monkeypatch, stop_all=lambda **kwargs: calls.append(kwargs) or execution)

    prepared, _terminated = lifecycle.prepare_project_stop(app, force=False, trigger='stop_all', reason='stop_all')

    # Nothing can be admitted, dispatched or woken from the first worker's answer to the lifecycle turning stopping.
    assert events == [
        'claude:status:locked=True', 'codex:status:locked=True',
        'claude:status:locked=True', 'claude:sleep:locked=True', 'claude:status:locked=True',
        'codex:status:locked=True', 'codex:sleep:locked=True', 'codex:status:locked=True',
        'stopping:locked=True', 'residency_closed',
    ]
    assert prepared is execution
    assert [(call['force'], [worker.agent_name for worker in call['settled_workers']]) for call in calls] == [
        (False, ['claude', 'codex'])
    ]
    assert team.d._residency.stats()['closed'] is True
    assert team.d._runtime_state.auto_reply_delivery_on_complete is False
    assert app.project_stop_requested is True and app.lifecycle_store.load().phase == 'stopping'


def test_a_forced_stop_asks_no_worker_and_still_stops_first(team, monkeypatch):
    calls = []
    execution = NS(summary=NS(stopped_agents=team.names, unsettled_workers=(), cleanup_summaries=()), deferred_actions=())
    app = _app(team, monkeypatch, stop_all=lambda **kwargs: calls.append(kwargs) or execution)

    assert lifecycle.prepare_project_stop(app, force=True, trigger='stop_all', reason='stop_all') == (execution, ())
    assert all(worker.ops() == [] for worker in team.workers.values())
    assert calls == [{'force': True, 'settled_workers': None}]
    assert app.project_stop_requested is True and app.lifecycle_store.load().phase == 'stopping'
    assert team.d._residency.stats()['closed'] is True


def _records(team):
    return {name: _record(NS(layout=team.layout, agent=name), team.workers[name].identity) for name in team.names}


def _stop_team(team, monkeypatch, *, namespace, terminate=lambda **kwargs: None):
    monkeypatch.setattr(stop_service, 'terminate_runtime_pids', terminate)
    return stop_service.stop_all_project(
        project_root=team.layout.project_root,
        project_id=team.ctx.project_id,
        paths=team.layout,
        registry=team.d._registry,
        project_namespace=namespace,
        clock=lambda: _NOW,
        force=False,
        cleanup_project_tmux_orphans_by_socket_fn=lambda **kwargs: (),
        tmux_cleanup_history_store_cls=lambda paths: NS(append=lambda event: None),
    )


class _Namespace:
    def __init__(self, failure=None):
        self.destroyed, self.failure = [], failure

    def destroy(self, **kwargs):
        if self.failure is not None:
            raise self.failure
        self.destroyed.append(kwargs)


def test_a_settled_workers_record_follows_the_namespace_that_took_its_pane(team, monkeypatch):
    records = _records(team)
    namespace = _Namespace()

    execution = _stop_team(team, monkeypatch, namespace=namespace)

    assert all(path.exists() for path in records.values())  # the panes are still there until the namespace goes
    execution.deferred_actions[0]()
    assert namespace.destroyed == [{'reason': 'stop_all', 'force': False}]
    assert not any(path.exists() for path in records.values())


def test_a_failed_teardown_keeps_every_settled_workers_record(team, monkeypatch):
    records = _records(team)

    def failing_terminate(**kwargs):
        raise RuntimeError('tmux is gone')

    with pytest.raises(RuntimeError, match='tmux is gone'):
        _stop_team(team, monkeypatch, namespace=_Namespace(), terminate=failing_terminate)
    assert all(path.exists() for path in records.values())

    namespace = _Namespace(failure=RuntimeError('tmux is gone'))
    execution = _stop_team(team, monkeypatch, namespace=namespace)
    with pytest.raises(RuntimeError, match='tmux is gone'):
        execution.deferred_actions[0]()
    assert all(path.exists() for path in records.values())  # the panes may have outlived it


def test_only_a_job_whose_last_record_is_running_keeps_its_worker_in_flight(team):
    # The job log is append-only: a finished job keeps the record that once said it was running.
    _job(team, 'claude', 'job-1', JobStatus.RUNNING, JobStatus.COMPLETED)
    _job(team, 'codex', 'job-2', JobStatus.RUNNING, JobStatus.FAILED)

    settled, unsettled = _gate(team, dispatcher=team.d)

    assert unsettled == {} and [worker.agent_name for worker in settled] == ['claude', 'codex']

    _job(team, 'claude', 'job-3', JobStatus.RUNNING)  # still running beside the finished one
    _job(team, 'codex', 'job-4', JobStatus.QUEUED)  # not claimed yet: no worker holds it
    assert stop_service.task_in_flight(team.d, 'claude') is True
    assert stop_service.task_in_flight(team.d, 'codex') is False



def test_a_task_the_dispatcher_proves_outranks_a_binding_that_refuses_a_busy_runtime(team, monkeypatch):
    # A busy runtime fails the binding's identity checks; the dispatcher's own ledger still says why.
    monkeypatch.setattr(
        m, 'Binding',
        lambda dispatcher, name: (_ for _ in ()).throw(w.Blocked('runtime_unknown'))
        if name == 'claude' else team.workers[name],
    )
    team.d._state.mark_active('claude', 'job-1')

    settled, unsettled = _gate(team, dispatcher=team.d)

    assert unsettled == {'claude': 'task_in_flight'} and settled == ()
    assert team.workers['claude'].ops() == []  # never asked: the task is the dispatcher's own proof
    assert team.workers['codex'].ops() == ['status']

    team.d._state.clear_active('claude', job_id='job-1')  # with no task to prove, the same refusal is what it is
    settled, unsettled = _gate(team, dispatcher=team.d)
    assert unsettled == {'claude': 'runtime_unknown'} and settled == ()


def test_an_ordinary_pane_with_a_task_in_flight_is_left_to_the_stop_not_the_gate(fx):
    _ordinary(fx)
    fx.d._state.mark_active('claude', 'job-1')

    settled, unsettled = _gate(fx, dispatcher=fx.d)

    assert unsettled == {} and settled == ()
    assert fx.worker.ops() == [] and fx.asked == []


def test_a_record_that_now_names_another_binding_is_never_dropped(team, monkeypatch):
    records = _records(team)
    execution = _stop_team(team, monkeypatch, namespace=_Namespace())
    later = _record(NS(layout=team.layout, agent='claude'), {'launch': 'later'})  # a relaunch wrote its own meanwhile
    assert later == records['claude']

    execution.deferred_actions[0]()

    assert json.loads(later.read_text(encoding='utf-8'))['binding'] == {'launch': 'later'}
    assert not records['codex'].exists()


def test_without_a_namespace_the_records_follow_the_cleanup_that_took_the_panes(team, monkeypatch):
    records = _records(team)

    _stop_team(team, monkeypatch, namespace=None)

    assert not any(path.exists() for path in records.values())


def test_a_deferred_drop_leaves_a_record_that_no_longer_names_its_binding(fx):
    record = _record(fx, fx.worker.identity, phase='hibernated', checkpoint=CP)
    settled = wl.settle(fx.d, 'claude', defer_record_drop=True)
    _record(fx, {'launch': 'later'}, phase='hibernated', checkpoint=CP)

    settled.drop_record()

    assert json.loads(record.read_text(encoding='utf-8'))['binding'] == {'launch': 'later'}


def test_a_refused_shutdown_leaves_the_daemon_serving():
    refused = stop_service.refused_stop(project_id='proj', paths=NS(ccbd_socket_path='/tmp/ccb.sock'),
                                        unsettled={'claude': 'task_in_flight'})
    requested = []
    app = NS(
        execute_project_stop=lambda **kwargs: refused.summary,
        socket_server=NS(request_shutdown=lambda: requested.append('request_shutdown')),
    )

    payload, after_response = build_shutdown_handler(app)({})
    if after_response is not None:
        after_response()

    assert payload['state'] == 'worker_not_settled' and requested == []


def test_a_settled_worker_keeps_its_record_until_its_caller_drops_it(fx):
    record = _record(fx, fx.worker.identity, phase='hibernated', checkpoint=CP)

    settled = wl.settle(fx.d, 'claude', defer_record_drop=True)

    assert (settled.phase, settled.hibernated) == ('hibernated', True) and record.exists()
    settled.drop_record()
    assert not record.exists()
    settled.drop_record()  # what is gone stays gone
    assert fx.worker.ops() == ['status', 'sleep', 'status']


def test_inspect_refuses_what_settle_refuses_and_changes_nothing(fx):
    fx.worker.status = _status(**BUSY)
    with pytest.raises(wl.WorkerBusy) as refused:
        wl.inspect(fx.d, 'claude')
    assert refused.value.reason == 'native_tool' and fx.worker.ops() == ['status']

    fx.worker.status = _status()
    record = _record(fx, fx.worker.identity, phase='hibernated', checkpoint=CP)
    examined = wl.inspect(fx.d, 'claude')
    assert (examined.phase, examined.hibernated, examined.drop_record) == ('resident', False, None)
    assert fx.worker.ops() == ['status', 'status'] and record.exists()


def test_the_record_of_another_binding_refuses_before_the_worker_is_asked_to_close(fx):
    record = _record(fx, {'launch': 'earlier'}, phase='hibernated', checkpoint=CP)
    with pytest.raises(wl.WorkerBusy, match='checkpoint_owner_changed'):
        wl.settle(fx.d, 'claude')
    assert fx.worker.ops() == ['status'] and json.loads(record.read_text(encoding='utf-8'))['binding'] == {'launch': 'earlier'}


__all__ = []
