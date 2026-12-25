"""Dedicated residency workers during startup: orphan-cleanup protection and control readiness."""
from __future__ import annotations

from functools import partial
import json
import os
from pathlib import Path
import time
from dataclasses import replace
from types import SimpleNamespace as NS
from ccbd.services.project_namespace_pane import ProjectNamespacePaneRecord, same_tmux_socket_path
import pytest

from ccbd.models import CcbdStartupAgentResult
from ccbd.services.dispatcher_runtime.residency_runtime import managed, workers
from ccbd.services.project_namespace_pane import same_tmux_socket_path
from ccbd.start_flow import _deps as start_flow_deps
from ccbd.start_flow_runtime import service_tmux, worker_readiness
from ccbd.start_flow_runtime.service import run_start_flow
from ccbd.start_flow_runtime.worker_readiness import FAILED, PENDING, READY, WorkerControl, readiness_point
from ccbd.start_flow_runtime.worker_sidecar import worker_sidecars
from ccbd.start_runtime.cleanup import cleanup_start_tmux_orphans as cleanup_start_tmux_orphans_impl
from cli.services.tmux_project_cleanup_runtime import cleanup_project_tmux_orphans_by_socket
from provider_backends.residency import transport
from runtime_observability import StartupReadinessRecorder
from terminal_runtime.tmux_readiness import TmuxTransientServerUnavailable

PROJECT = 'proj-startup'
SOCKET = '/tmp/ccb-startup.sock'
OTHER_SOCKET = '/tmp/ccb-other.sock'
# Panes each tmux server owns for the project, live pane identities, and the kills asked of a server.
OWNED: dict[str | None, tuple[str, ...]] = {}
PANES: dict[tuple[str | None, str], object] = {}
KILLED: list[tuple[str | None, str]] = []
INSPECTED: list[tuple[str | None, str]] = []
# Panes whose tmux description fails transiently during a test.
UNDESCRIBABLE: set[tuple[str | None, str]] = set()


@pytest.fixture(autouse=True)
def _servers():
    for store in (OWNED, PANES, UNDESCRIBABLE):
        store.clear()
    del KILLED[:]
    del INSPECTED[:]
    yield


class _Server:
    """One tmux server: the project panes it owns and every kill it is asked for."""

    def __init__(self, *, socket_name: str | None = None, socket_path: str | None = None) -> None:
        self.socket_path = socket_path

    def list_panes_by_user_options(self, expected: dict[str, str]) -> list[str]:
        assert expected == {'@ccb_project_id': PROJECT}
        return list(OWNED.get(self.socket_path, ()))

    def kill_tmux_pane(self, pane_id: str) -> None:
        KILLED.append((self.socket_path, pane_id))


def _inspect(backend, pane_id: str):
    INSPECTED.append((backend.socket_path, pane_id))
    if (backend.socket_path, pane_id) in UNDESCRIBABLE:
        raise TmuxTransientServerUnavailable('server busy')
    return PANES.get((backend.socket_path, pane_id))


def _deps():
    """The start flow's collaborators, with the real cleanup arithmetic and a fake tmux server."""
    return NS(
        tmux_backend_cls=_Server,
        inspect_project_namespace_pane_fn=_inspect,
        same_tmux_socket_path_fn=same_tmux_socket_path,
        cleanup_start_tmux_orphans_impl=cleanup_start_tmux_orphans_impl,
        cleanup_project_tmux_orphans_by_socket_fn=partial(
            cleanup_project_tmux_orphans_by_socket,
            backend_factory=_Server,
            tmux_available_fn=lambda name: '/usr/bin/tmux',
            current_pane_id=None,
        ),
        tmux_cleanup_history_store_cls=lambda paths: NS(append=lambda event: None),
    )


def _sidecar(ccb_dir: Path, agent: str, *, provider: str = 'claude', pane: str = '%5', launch: str = 'launch-1',
             socket: str | None = SOCKET, omp: bool = False, **extra) -> Path:
    payload = dict(agent_name=agent, provider=provider, ccb_project_id=PROJECT, ccb_session_id=launch,
                   pane_id=pane, tmux_socket_path=socket, active=True)
    payload['omp_worker_signature' if omp else 'ccb_worker_signature'] = 'signature'
    payload['omp_worker_mode' if omp else 'ccb_worker_mode'] = 'ondemand' if omp else 'auto'
    payload.update(extra)
    path = ccb_dir / f'.{provider}-{agent}-session'
    path.write_text(json.dumps(payload), encoding='utf-8')
    return path


def _pane(**overrides):
    record = NS(pane_id='%5', agent_label='alpha', project_id=PROJECT, managed_by='ccbd',
                ccb_session_id='launch-1', alive=True)
    for key, value in overrides.items():
        setattr(record, key, value)
    return record


def _cleanup(ccb_dir: Path, *, active_panes_by_socket: dict | None = None):
    actions: list[str] = []
    summaries = service_tmux.cleanup_tmux_orphans_if_needed(
        _deps(),
        cleanup_tmux_orphans=True,
        project_id=PROJECT,
        paths=NS(ccb_dir=ccb_dir),
        active_panes_by_socket=dict(active_panes_by_socket or {}),
        project_socket_active_panes=['%0'],
        tmux_socket_path=SOCKET,
        clock=lambda: 'now',
        actions_taken=actions,
    )
    return tuple(summaries), actions


# --- generic orphan cleanup keeps worker panes -----------------------------------------------


def test_start_cleanup_keeps_an_omitted_worker_pane_and_kills_ordinary_orphans(tmp_path: Path) -> None:
    ccb_dir = tmp_path / '.ccb'
    ccb_dir.mkdir()
    _sidecar(ccb_dir, 'alpha')  # a worker this start neither planned nor registered
    OWNED[SOCKET] = ('%0', '%5', '%9')
    PANES[(SOCKET, '%5')] = _pane()

    summaries, actions = _cleanup(ccb_dir)

    assert [(item.owned_panes, item.orphaned_panes, item.killed_panes) for item in summaries] == [
        (('%0', '%5', '%9'), ('%9',), ('%9',))
    ]
    assert KILLED == [(SOCKET, '%9')]
    assert 'protect_worker_panes:%5@' + SOCKET in actions
    assert 'cleanup_tmux_orphans:killed=1' in actions


@pytest.mark.parametrize('record', [
    _pane(ccb_session_id='launch-2'),  # the pane was respawned by another launch
    _pane(agent_label='beta'),
    _pane(project_id='proj-other'),
    _pane(managed_by=''),
    _pane(alive=False),
    None,
])
def test_start_cleanup_treats_a_pane_without_the_worker_identity_as_ordinary(tmp_path: Path, record) -> None:
    ccb_dir = tmp_path / '.ccb'
    ccb_dir.mkdir()
    _sidecar(ccb_dir, 'alpha')
    OWNED[SOCKET] = ('%0', '%5', '%9')
    PANES[(SOCKET, '%5')] = record

    summaries, actions = _cleanup(ccb_dir)

    assert [item.killed_panes for item in summaries] == [('%5', '%9')]
    assert [action for action in actions if action.startswith('protect_worker_panes')] == []


def test_start_cleanup_keeps_a_worker_pane_tmux_cannot_describe_right_now(tmp_path: Path) -> None:
    ccb_dir = tmp_path / '.ccb'
    ccb_dir.mkdir()
    _sidecar(ccb_dir, 'alpha')
    OWNED[SOCKET] = ('%0', '%5', '%9')
    UNDESCRIBABLE.add((SOCKET, '%5'))

    summaries, actions = _cleanup(ccb_dir)

    assert [item.killed_panes for item in summaries] == [('%9',)]
    assert 'protect_worker_panes:%5@' + SOCKET in actions


def test_start_cleanup_queries_no_pane_without_a_live_worker_sidecar(tmp_path: Path) -> None:
    ccb_dir = tmp_path / '.ccb'
    ccb_dir.mkdir()
    _sidecar(ccb_dir, 'alpha').unlink()
    (ccb_dir / '.claude-alpha-session').write_text(json.dumps(dict(
        agent_name='alpha', provider='claude', ccb_project_id=PROJECT, ccb_session_id='launch-1', pane_id='%5',
    )), encoding='utf-8')  # an ordinary launch
    OWNED[SOCKET] = ('%0', '%5', '%9')

    summaries, actions = _cleanup(ccb_dir)

    assert [item.killed_panes for item in summaries] == [('%5', '%9')]
    assert INSPECTED == []
    assert [action for action in actions if action.startswith('protect_worker_panes')] == []


def test_start_cleanup_keeps_a_worker_pane_on_another_tmux_server(tmp_path: Path) -> None:
    ccb_dir = tmp_path / '.ccb'
    ccb_dir.mkdir()
    _sidecar(ccb_dir, 'alpha', socket=OTHER_SOCKET)
    OWNED[SOCKET] = ('%0', '%9')
    OWNED[OTHER_SOCKET] = ('%5', '%7')
    PANES[(OTHER_SOCKET, '%5')] = _pane()

    summaries, actions = _cleanup(ccb_dir, active_panes_by_socket={OTHER_SOCKET: ['%7']})

    assert {item.socket_name: item.killed_panes for item in summaries} == {SOCKET: ('%9',), OTHER_SOCKET: ()}
    assert 'protect_worker_panes:%5@' + OTHER_SOCKET in actions


def test_worker_sidecars_name_only_live_worker_launches_of_the_project(tmp_path: Path) -> None:
    _sidecar(tmp_path, 'alpha', provider='omp', omp=True)
    _sidecar(tmp_path, 'beta')
    _sidecar(tmp_path, 'gamma', active=False)
    _sidecar(tmp_path, 'delta', ccb_project_id='proj-other')
    (tmp_path / '.claude-epsilon-session').write_text('{}', encoding='utf-8')
    (tmp_path / 'ccb.config').write_text('alpha:claude\n', encoding='utf-8')

    assert [(item.agent_name, item.pane_id, item.socket_path, item.omp) for item in worker_sidecars(tmp_path, PROJECT)] == [
        ('beta', '%5', SOCKET, False),
        ('alpha', '%5', SOCKET, True),
    ]
    assert worker_sidecars(tmp_path / 'missing', PROJECT) == ()


# --- worker control readiness while mounting --------------------------------------------------


class _Control:
    """The daemon's verified binding of one worker, replaced: it records what a mount asks of it."""

    pid = 777

    def __init__(self, answer) -> None:
        self._answer = answer
        self.ops: list[str] = []

    def call(self, op: str, *, commit=None, **fields):
        assert commit is None, 'a mount must never commit a worker transition'
        self.ops.append(op)
        return self._answer()


def _rest(phase: str) -> dict:
    return dict(session_id='', revision='', idle=False, reason=phase, pid=None, runtime_instance_id='')


def _status(phase: str) -> dict:
    """A supervisor answer shaped like the wire contract; ``resident`` names a live child."""
    if phase == 'resident':
        return dict(phase='resident', child=10, born=555, checkpoint=None, detail='', probe=dict(
            session_id='native', revision='rev', idle=True, reason='idle', pid=10, runtime_instance_id='instance'))
    return dict(phase=phase, child=None, born=None, checkpoint=None, detail='', probe=_rest(phase))


def _start_deps(provider: str):
    def prepared(**kwargs):
        return tuple(NS(agent_name=name, spec=NS(provider=provider), plan=NS(workspace_path='/ws'), binding=None,
                        raw_binding=None, stale_binding=False, window_name=None, provider_prepared=None,
                        provider_prepare_ms=0.0, binding_reject_reason=None) for name in kwargs['targets'])

    def started(**kwargs):
        return NS(actions_taken=(), socket_name=None, runtime_pane_id=None, project_socket_active_pane_id=None,
                  agent_result=CcbdStartupAgentResult(agent_name=kwargs['agent_name'], provider=provider,
                                                       action='launched', health='healthy', workspace_path='/ws',
                                                       timings_ms={}))

    return replace(
        start_flow_deps(),
        build_project_layout_plan_fn=lambda config, requested_agents=(), **kwargs: NS(
            target_agent_names=tuple(requested_agents)),
        prepare_start_agents_fn=prepared,
        start_agent_runtime_impl=started,
        tmux_backend_cls=_Server,
        inspect_project_namespace_pane_fn=_inspect,
    )


def _mount(tmp_path: Path, monkeypatch, answers: dict, *, omp: bool = False, worker: bool = True,
           lease_pid='self', wait_s: float = 0.0, pane: bool = True):
    """One non-interactive mount of ``answers``' agents in a process the project lease names as mounted."""
    provider = 'omp' if omp else 'claude'
    ccb_dir = tmp_path / '.ccb'
    ccb_dir.mkdir()
    controls = {name: _Control(answer) for name, answer in answers.items()}
    for index, name in enumerate(answers):
        if worker:
            _sidecar(ccb_dir, name, provider=provider, omp=omp, pane=f'%{5 + index}')
        if pane:
            PANES[(SOCKET, f'%{5 + index}')] = _pane(agent_label=name)
    lease_path = ccb_dir / 'lease.json'
    lease_path.write_text(json.dumps(dict(
        ccbd_pid=os.getpid() if lease_pid == 'self' else lease_pid, mount_state='mounted', generation=1,
    )), encoding='utf-8')
    monkeypatch.setattr(workers if omp else managed, 'Binding', lambda dispatcher, name: controls[name])
    monkeypatch.setattr(transport, 'process', lambda pid: (_Control.pid, 555))
    monkeypatch.setattr(worker_readiness, 'CONTROL_WAIT_S', wait_s)
    monkeypatch.setattr(worker_readiness, 'CONTROL_POLL_S', 0.0)
    recorder = StartupReadinessRecorder(
        trace_id='trace_' + 'a' * 32,
        origin_ns=time.perf_counter_ns() - 1_000_000,
        attach_mode='no_attach',
        expected_daemon_generation=1,
        keeper_startup_id=None,
        points={},
    )
    summary = run_start_flow(
        project_root=tmp_path,
        project_id=PROJECT,
        paths=NS(ccb_dir=ccb_dir, ccbd_lease_path=lease_path, ccbd_socket_path=SOCKET),
        config=NS(agents={name: NS(provider=provider) for name in answers}, cmd_enabled=False),
        runtime_service=NS(_registry=NS(spec_for=lambda name: NS(provider=provider))),
        requested_agents=tuple(answers),
        restore=False,
        auto_permission=False,
        cleanup_tmux_orphans=False,
        interactive_tmux_layout=False,
        tmux_socket_path=None,
        tmux_session_name=None,
        tmux_workspace_window_name=None,
        namespace_epoch=None,
        workspace_window_id=None,
        workspace_epoch=None,
        namespace_agent_panes=None,
        namespace_cmd_pane=None,
        namespace_pane_records=None,
        namespace_active_panes=None,
        namespace_topology_managed=False,
        namespace_backend_family=None,
        namespace_backend_impl=None,
        fresh_namespace=False,
        fresh_workspace=False,
        restart_agent_panes=None,
        clock=lambda: 'now',
        readiness_recorder=recorder,
        deps=_start_deps(provider),
    )
    points = recorder.to_record(startup_run_id=None, daemon_generation=1)['points']
    return NS(summary=summary, points=points, controls=controls)


@pytest.mark.parametrize('phase', ['cold', 'hibernated', 'waking', 'resident'])
def test_mount_reports_agents_ready_once_the_worker_answers_status(tmp_path: Path, monkeypatch, phase: str) -> None:
    result = _mount(tmp_path, monkeypatch, {'alpha': lambda: _status(phase)})

    point = result.points['T4_requested_agents_ready']
    assert (point['status'], point['source'], point['agents']) == (
        'reached', 'ccbd_start_flow_authority_committed', ['alpha'],
    )
    assert result.points['T6_fully_warm']['status'] == 'reached'
    assert 'worker_control_ready:alpha:' + phase in result.summary.actions_taken
    assert result.controls['alpha'].ops == ['status']
    assert INSPECTED == [(SOCKET, '%5')]


def test_mount_fails_readiness_for_a_blocked_worker_without_driving_it(tmp_path: Path, monkeypatch) -> None:
    result = _mount(tmp_path, monkeypatch, {'alpha': lambda: _status('blocked'), 'beta': lambda: _status('cold')})

    for name in ('T4_requested_agents_ready', 'T6_fully_warm'):
        assert (result.points[name]['status'], result.points[name]['source']) == (
            'failed_before_ready', 'ccbd_start_flow_worker_control_failed',
        )
        assert result.points[name]['agents'] == ['beta']
    assert 'worker_control_failed:alpha:worker_blocked' in result.summary.actions_taken
    assert result.summary.started == ('alpha', 'beta')  # authority stays as committed; readiness tells the truth
    assert [control.ops for control in result.controls.values()] == [['status'], ['status']]


def test_mount_fails_readiness_when_the_worker_pane_is_already_gone(tmp_path: Path, monkeypatch) -> None:
    def never():
        raise AssertionError('a missing pane has no worker to ask')

    result = _mount(tmp_path, monkeypatch, {'alpha': never}, pane=False)

    assert result.points['T4_requested_agents_ready']['status'] == 'failed_before_ready'
    assert 'worker_control_failed:alpha:worker_exited' in result.summary.actions_taken
    assert result.controls['alpha'].ops == []


@pytest.mark.parametrize('exc,reason', [
    (transport.Refused('denied'), 'control_denied'),
    (workers.Blocked('owner_conflict'), 'wrong_peer'),
])
def test_mount_fails_readiness_when_the_control_socket_is_not_this_daemons_worker(
    tmp_path: Path, monkeypatch, exc, reason,
) -> None:
    def refused():
        raise exc

    result = _mount(tmp_path, monkeypatch, {'alpha': refused})

    assert result.points['T4_requested_agents_ready']['status'] == 'failed_before_ready'
    assert 'worker_control_failed:alpha:' + reason in result.summary.actions_taken


def test_mount_fails_readiness_when_an_omp_worker_denies_the_daemon(tmp_path: Path, monkeypatch) -> None:
    def denied():
        raise ConnectionError('PermissionError')  # the OMP worker answers a refusal with the error's class name

    result = _mount(tmp_path, monkeypatch, {'alpha': denied}, omp=True)

    assert result.points['T4_requested_agents_ready']['status'] == 'failed_before_ready'
    assert 'worker_control_failed:alpha:control_denied' in result.summary.actions_taken


def test_mount_reports_an_omp_worker_from_its_own_status(tmp_path: Path, monkeypatch) -> None:
    result = _mount(tmp_path, monkeypatch, {'alpha': lambda: dict(phase='cold', child=None, born=None)}, omp=True)

    assert result.points['T4_requested_agents_ready']['status'] == 'reached'
    assert 'worker_control_ready:alpha:cold' in result.summary.actions_taken
    assert result.controls['alpha'].ops == ['status']


def test_mount_leaves_readiness_unreached_for_a_worker_that_never_answers(tmp_path: Path, monkeypatch) -> None:
    def silent():
        raise TimeoutError

    result = _mount(tmp_path, monkeypatch, {'alpha': silent})

    point = result.points['T4_requested_agents_ready']
    assert (point['status'], point['source'], point['agents']) == (
        'not_reached_at_rpc_return', 'ccbd_start_flow_worker_control_pending', [],
    )
    assert result.points['T6_fully_warm']['status'] == 'not_reached_at_rpc_return'
    assert 'worker_control_pending:alpha:TimeoutError' in result.summary.actions_taken
    assert result.controls['alpha'].ops == ['status']  # one bounded attempt: a mount never waits on the dispatcher


def test_mount_waits_for_the_control_socket_only_within_its_budget(tmp_path: Path, monkeypatch) -> None:
    answers = iter([ConnectionRefusedError, ConnectionRefusedError, _status('cold')])
    result = _mount(tmp_path, monkeypatch, {'alpha': lambda: _next(answers)}, wait_s=30.0)

    assert result.controls['alpha'].ops == ['status', 'status', 'status']
    assert result.points['T4_requested_agents_ready']['status'] == 'reached'


def _next(answers):
    answer = next(answers)
    if isinstance(answer, BaseException):
        raise answer
    return answer


def test_mount_does_not_ask_a_worker_from_a_process_the_lease_does_not_name(tmp_path: Path, monkeypatch) -> None:
    def never():
        raise AssertionError('a worker answers only the mounted daemon')

    result = _mount(tmp_path, monkeypatch, {'alpha': never}, lease_pid=os.getpid() + 1)

    assert INSPECTED == []
    assert result.controls['alpha'].ops == []
    assert result.points['T4_requested_agents_ready']['status'] == 'reached'
    assert [action for action in result.summary.actions_taken if action.startswith('worker_control')] == []


def test_mount_without_a_worker_keeps_committed_authority_as_readiness(tmp_path: Path, monkeypatch) -> None:
    def never():
        raise AssertionError('an ordinary pane has no worker control status')

    result = _mount(tmp_path, monkeypatch, {'alpha': never}, worker=False)

    assert INSPECTED == []
    point = result.points['T4_requested_agents_ready']
    assert (point['status'], point['source'], point['agents']) == (
        'reached', 'ccbd_start_flow_authority_committed', ['alpha'],
    )
    assert result.points['T6_fully_warm']['status'] == 'reached'
    assert 'worker_control_verify' in result.summary.timings_ms


def test_readiness_point_prefers_failure_then_pending_then_committed_authority() -> None:
    agents = ('alpha', 'beta')
    assert readiness_point((), agents) == ('reached', 'ccbd_start_flow_authority_committed', agents)
    assert readiness_point((WorkerControl('beta', PENDING, 'cold'),), agents) == (
        'not_reached_at_rpc_return', 'ccbd_start_flow_worker_control_pending', ('alpha',),
    )
    assert readiness_point((WorkerControl('alpha', READY, 'resident'), WorkerControl('beta', FAILED, 'x')), agents) == (
        'failed_before_ready', 'ccbd_start_flow_worker_control_failed', ('alpha',),
    )


# --- the start's own placeholder, where the pane id of a retired worker landed -------------------

SESSION, EPOCH, BIRTH = 'ccb-proj-startup', 2, 169174374


def _topology_pane(**overrides) -> ProjectNamespacePaneRecord:
    """The agent's pane in the topology a start just created: alive, tagged for the agent, no launch, empty."""
    fields = dict(pane_id='%5', session_name=SESSION, window_id='@0', window_name='main', ccb_window='main',
                  role='agent', slot_key='alpha', agent_label='alpha', ccb_session_id=None, project_id=PROJECT,
                  managed_by='ccbd', namespace_epoch=EPOCH, alive=True, pane_pid=4242, pane_current_command='sh')
    return ProjectNamespacePaneRecord(**{**fields, **overrides})


def _proof(monkeypatch, record, *, argv=None, births=(BIRTH, BIRTH), **overrides):
    """The proof a start built for ``alpha``'s pane ``%5``, over a pane tmux describes and its process."""
    from ccbd.start_flow_runtime import service

    asked, starts = [], iter(births)

    def inspect(backend, pane_id, *, launch_evidence=False):
        asked.append((backend._socket_path, pane_id, launch_evidence))
        return record

    def process(pid):
        if pid is None:
            raise ProcessLookupError  # what /proc answers for no live process
        return 1973, next(starts)

    monkeypatch.setattr(service.transport, 'process', process)
    monkeypatch.setattr(service, '_process_argv',
                        lambda pid: tuple(service._PLACEHOLDER_ARGV if argv is None else argv))
    arguments = dict(
        tmux_backend=NS(_socket_path=SOCKET, socket_path=SOCKET), tmux_socket_path=SOCKET,
        inspect_project_namespace_pane_fn=inspect, project_id=PROJECT, tmux_session_name=SESSION,
        namespace_epoch=EPOCH, window_name='main', agent_name='alpha', pane_id='%5',
    )
    return service._fresh_placeholder_proof(**{**arguments, **overrides}), asked


def test_the_starts_own_placeholder_is_proved_live_from_tmux_and_the_pane_process(monkeypatch):
    proves, asked = _proof(monkeypatch, _topology_pane())

    assert proves(SOCKET, '%5') is True
    assert asked == [(SOCKET, '%5', True)]  # of the project socket, with launch evidence, settling for nothing


@pytest.mark.parametrize('record,argv,births', [
    (_topology_pane(ccb_session_id='launch-9'), None, (1, 1)),  # a pane with a launch of its own
    (_topology_pane(agent_label='beta'), None, (1, 1)),
    (_topology_pane(slot_key='beta'), None, (1, 1)),
    (_topology_pane(session_name='ccb-other'), None, (1, 1)),
    (_topology_pane(project_id='another-project'), None, (1, 1)),
    (_topology_pane(managed_by=''), None, (1, 1)),
    (_topology_pane(window_name='side', ccb_window=None), None, (1, 1)),
    (_topology_pane(namespace_epoch=1), None, (1, 1)),  # the epoch of a namespace reused
    (_topology_pane(alive=False), None, (1, 1)),
    (_topology_pane(pane_pid=None), None, (1, 1)),
    (_topology_pane(), (b'sh', b'-lc', b'exec omp'), (1, 1)),  # a shell that is not the placeholder
    (_topology_pane(), (b'sh', b'-c', b'while :; do sleep 3600; done'), (1, 1)),  # the same loop, another argv
    (_topology_pane(), None, (1, 2)),  # the pid was reused between the two reads
    (None, None, (1, 1)),  # tmux could not describe the pane
])
def test_nothing_but_the_canonical_placeholder_of_the_current_topology_is_proved(monkeypatch, record, argv, births):
    proves, _ = _proof(monkeypatch, record, argv=argv, births=births)

    assert proves(SOCKET, '%5') is False


@pytest.mark.parametrize('socket_path,named', [(OTHER_SOCKET, '%5'), (SOCKET, '%6')])
def test_a_launch_record_of_another_socket_or_pane_does_not_reach_tmux(monkeypatch, socket_path, named):
    proves, asked = _proof(monkeypatch, _topology_pane())

    assert proves(socket_path, named) is False
    assert asked == []


@pytest.mark.parametrize('missing', ['tmux_socket_path', 'tmux_session_name', 'namespace_epoch', 'pane_id'])
def test_without_a_socket_a_session_an_epoch_or_a_tmux_pane_there_is_no_proof_to_give(monkeypatch, missing):
    proves, _ = _proof(monkeypatch, _topology_pane(), **{missing: None})

    assert proves is None


def _fresh_start(tmp_path: Path, **changes) -> list[dict]:
    """One background start of ``alpha`` into the pane the topology it created assigned: what the
    launch was handed."""
    handed = []

    def started(**kwargs):
        handed.append(kwargs)
        return NS(actions_taken=(), socket_name=None, runtime_pane_id=None, project_socket_active_pane_id=None,
                  agent_result=CcbdStartupAgentResult(agent_name='alpha', provider='claude', action='launched',
                                                       health='healthy', workspace_path='/ws', timings_ms={}))

    def prepared(**kwargs):
        return tuple(NS(agent_name=name, spec=NS(provider='claude'), plan=NS(workspace_path='/ws'), binding=None,
                        raw_binding=None, stale_binding=False, window_name='main', provider_prepared=None,
                        provider_prepare_ms=0.0, binding_reject_reason=None) for name in kwargs['targets'])

    arguments = dict(
        project_root=tmp_path,
        project_id=PROJECT,
        paths=NS(ccb_dir=tmp_path / '.ccb', ccbd_socket_path=SOCKET),
        config=NS(agents={'alpha': NS(provider='claude')}, cmd_enabled=False),
        runtime_service=NS(_registry=NS(spec_for=lambda name: NS(provider='claude'))),
        requested_agents=('alpha',),
        restore=False,
        auto_permission=False,
        cleanup_tmux_orphans=False,
        interactive_tmux_layout=False,
        tmux_socket_path=SOCKET,
        tmux_session_name=SESSION,
        tmux_workspace_window_name=None,
        namespace_epoch=EPOCH,
        workspace_window_id='@0',
        workspace_epoch=None,
        namespace_agent_panes={'alpha': '%5'},
        namespace_cmd_pane=None,
        namespace_pane_records=None,
        namespace_active_panes=None,
        namespace_topology_managed=True,
        namespace_backend_family=None,
        namespace_backend_impl='tmux',
        fresh_namespace=True,
        fresh_workspace=False,
        restart_agent_panes=None,
        clock=lambda: 'now',
        readiness_recorder=None,
        deps=replace(
            start_flow_deps(),
            build_project_layout_plan_fn=lambda config, requested_agents=(), **kwargs: NS(
                target_agent_names=tuple(requested_agents)),
            prepare_start_agents_fn=prepared,
            start_agent_runtime_impl=started,
            tmux_backend_cls=lambda *, socket_path=None: NS(_socket_path=socket_path, socket_path=socket_path),
            inspect_project_namespace_pane_fn=_inspect,
        ),
    )
    run_start_flow(**{**arguments, **changes})
    return handed


def test_a_start_that_created_its_namespace_hands_its_own_agent_pane_to_the_worker_gate(tmp_path, monkeypatch):
    from ccbd.start_flow_runtime import service

    proof, built = object(), {}

    def build(**kwargs):
        built.update(kwargs)
        return proof

    monkeypatch.setattr(service, '_fresh_placeholder_proof', build)

    handed = _fresh_start(tmp_path)

    assert [item['worker_gate_placeholder_fn']('alpha') for item in handed] == [proof]
    assert built['tmux_backend']._socket_path == SOCKET
    assert {key: value for key, value in built.items() if key != 'tmux_backend'} == dict(
        tmux_socket_path=SOCKET, inspect_project_namespace_pane_fn=_inspect, project_id=PROJECT,
        tmux_session_name=SESSION, namespace_epoch=EPOCH, window_name='main', agent_name='alpha', pane_id='%5')


@pytest.mark.parametrize('changes', [
    dict(fresh_namespace=False),  # a reused namespace vouches for none of its panes
    dict(fresh_namespace=False, fresh_workspace=True),  # a recreated workspace is no new namespace
    dict(namespace_topology_managed=False, tmux_socket_path=None, tmux_session_name=None, namespace_epoch=None),
    dict(namespace_agent_panes=None),  # no topology pane to launch into
    dict(restart_agent_panes={'alpha': '%5'}),  # a restart of this call replaced the pane
    dict(namespace_backend_family='herdr-native', namespace_backend_impl='herdr'),
])
def test_no_proof_is_given_unless_this_start_created_the_exact_pane_it_launches_into(tmp_path, changes):
    handed = _fresh_start(tmp_path, **changes)

    assert handed or changes == dict(namespace_backend_family='herdr-native', namespace_backend_impl='herdr')
    assert all('worker_gate_placeholder_fn' not in item for item in handed)


def test_a_topology_pane_other_than_the_one_launched_into_is_proved_by_nothing(tmp_path, monkeypatch):
    from cli.services.tmux_start_layout import TmuxStartLayout
    from ccbd.start_flow_runtime import service

    def never(**kwargs):
        pytest.fail('no proof may be built for a pane the topology did not assign')

    monkeypatch.setattr(service, 'tmux_layout_for_start',
                        lambda *args, **kwargs: TmuxStartLayout(cmd_pane_id=None, agent_panes={'alpha': '%6'}))
    monkeypatch.setattr(service, '_fresh_placeholder_proof', never)

    assert all('worker_gate_placeholder_fn' not in item for item in _fresh_start(tmp_path))
