"""A start fails closed on one agent alone, and never over a pane somebody else's transition owns.

A stopped, unbound agent's interrupted wake that nothing proves is typed by the restart boundary
(``interactive_hibernation_restart.WakeUnproven``), carried by the worker gate as
``worker_lifecycle.WorkerWakeUnproven``, and turned by the start into a per-agent blocked result
with rollout status ``partial`` while the next agent starts. A mounted retained pane the residency
coordinator is putting to sleep or opening is refused by the same gate as well: the start leaves
that pane, its record and its binding exactly as they are and reports the agent the same way.
Every other refusal still aborts the rollout as before, and nothing of the blocked agent is touched.
"""
from __future__ import annotations

from dataclasses import replace
from io import StringIO
import json
import time
from types import SimpleNamespace as NS

import pytest

from ccbd import interactive_hibernation_restart as restart
from ccbd import worker_lifecycle as wl
from ccbd.models import CcbdStartupAgentResult
from ccbd.services.dispatcher_runtime.residency_runtime.workers import Blocked
from ccbd.start_flow import _deps as start_flow_deps
from ccbd.start_flow_runtime.service import run_start_flow
from ccbd.start_flow_runtime.summary import StartFlowSummary
from cli.phase2_runtime import handlers_start
from cli.render import render_start
from cli.services.start_runtime import _summary_from_start_payload
from runtime_observability import StartupReadinessRecorder

PROJECT = 'proj-wake-unproven'
SOCKET = '/tmp/ccb-wake-unproven.sock'
CODE = restart.WAKE_UNPROVEN
PANES = {'alpha': '%5', 'beta': '%6'}


# --- the worker gate -------------------------------------------------------------------------------


@pytest.fixture
def retained(tmp_path):
    """A dispatcher whose agent ``alpha`` retains an interactive record; nothing else is known about it."""
    record = tmp_path / 'agents' / 'alpha' / 'interactive-hibernation.json'
    record.parent.mkdir(parents=True)
    record.write_text('{"phase": "waking"}', encoding='utf-8')
    dispatcher = NS(_layout=NS(agent_dir=lambda name: tmp_path / 'agents' / name),
                    _registry=NS(spec_for=lambda name: NS(provider='codex')))
    return NS(dispatcher=dispatcher, record=record)


def _never_launch():
    pytest.fail('nothing may launch past a retained interactive record that was refused')


def test_an_unproven_wake_without_a_proven_pane_is_typed_and_leaves_the_record_unchanged(retained, monkeypatch):
    def refuse(source, name):
        assert (source, name) == (retained.dispatcher, 'alpha')
        raise restart.WakeUnproven('wake_receipt_missing')

    monkeypatch.setattr(restart, 'refuse_unproven_wake', refuse)
    before = retained.record.read_bytes()

    with pytest.raises(wl.WorkerWakeUnproven) as refused:
        wl.launch_past_worker(retained.dispatcher, 'alpha', _never_launch)

    assert isinstance(refused.value, wl.WorkerBusy)
    assert (refused.value.reason, refused.value.detail) == (CODE, 'wake_receipt_missing')
    assert retained.record.read_bytes() == before


def test_any_other_retained_record_keeps_the_ordinary_refusal_without_a_proven_pane(retained, monkeypatch):
    monkeypatch.setattr(restart, 'refuse_unproven_wake', lambda source, name: None)

    with pytest.raises(wl.WorkerBusy) as refused:
        wl.launch_past_worker(retained.dispatcher, 'alpha', _never_launch)

    assert type(refused.value) is wl.WorkerBusy and refused.value.reason == 'interactive_hibernation_active'


@pytest.mark.parametrize('raised,typed', [
    (restart.WakeUnproven('wake_receipt_missing'), True),
    (restart.WakeUnproven(), True),
    (Blocked('checkpoint_owner_changed'), False),  # an integrity refusal is never a partial start
    (Blocked('interactive_hibernation_active'), False),  # nor the same record refused without the type
    (RuntimeError('launch failed'), False),
])
def test_only_the_restart_boundaries_typed_refusal_survives_restore_sleep(retained, monkeypatch, raised, typed):
    def restore(*args, **kwargs):
        raise raised

    monkeypatch.setattr(restart, 'restore_sleep', restore)

    with pytest.raises(wl.WorkerBusy) as refused:
        wl.launch_past_worker(retained.dispatcher, 'alpha', _never_launch,
                              retained_pane=(SOCKET, '%5', {}, lambda *args: True))

    assert isinstance(refused.value, wl.WorkerWakeUnproven) is typed
    assert refused.value.reason == (CODE if typed else wl._reason(raised))


# --- the start flow --------------------------------------------------------------------------------


def _flow(tmp_path, started, *, recorder=None, trace, retained=None):
    """One background start of ``alpha`` and ``beta`` into the panes a topology assigned them.

    ``started`` decides what each agent's launch does: an exception is raised, anything else
    launches. ``trace`` receives the launches in the order they were asked for; the result
    names the panes the orphan cleanup was handed as active and those the start removed itself.
    ``retained`` maps an agent to the ``(phase, desired_state)`` of the interactive record its
    pane retains, which the registry then reports for it.
    """
    spared, killed = {}, []

    def start(**kwargs):
        name = kwargs['agent_name']
        trace.append(name)
        if isinstance(started[name], Exception):
            raise started[name]
        return NS(actions_taken=(), socket_name=None, runtime_pane_id=PANES[name],
                  project_socket_active_pane_id=PANES[name],
                  agent_result=CcbdStartupAgentResult(agent_name=name, provider='codex', action='launched',
                                                       health='healthy', workspace_path='/ws', timings_ms={}))

    def prepared(**kwargs):
        return tuple(NS(agent_name=name, spec=NS(provider='codex'), plan=NS(workspace_path='/ws'), binding=None,
                        raw_binding=None, stale_binding=False, window_name='main', provider_prepared=None,
                        provider_prepare_ms=0.0, binding_reject_reason=None) for name in kwargs['targets'])

    class Backend:
        def __init__(self, *, socket_path=None):
            self.socket_path = socket_path

        def kill_pane(self, pane_id):
            killed.append(pane_id)
    paths = NS(ccb_dir=tmp_path / '.ccb', ccbd_socket_path=SOCKET)
    registry = NS(spec_for=lambda name: NS(provider='codex'))
    if retained:
        paths.agent_dir = lambda name: tmp_path / 'agents' / name
        runtimes = {}
        for name, (phase, desired_state) in retained.items():
            record = tmp_path / 'agents' / name / 'interactive-hibernation.json'
            record.parent.mkdir(parents=True)
            record.write_text(json.dumps({'phase': phase}), encoding='utf-8')
            record.chmod(0o600)  # the daemon reads only a record the owner alone may
            runtimes[name] = NS(desired_state=desired_state, lifecycle_state='running', pane_id=PANES[name],
                                runtime_ref='tmux:' + PANES[name])
        registry.get = runtimes.get

    summary = run_start_flow(
        project_root=tmp_path,
        project_id=PROJECT,
        paths=paths,
        config=NS(agents={name: NS(provider='codex') for name in PANES}, cmd_enabled=False),
        runtime_service=NS(_registry=registry),
        requested_agents=tuple(PANES),
        restore=False,
        auto_permission=False,
        cleanup_tmux_orphans=True,
        interactive_tmux_layout=False,
        tmux_socket_path=SOCKET,
        tmux_session_name='ccb-' + PROJECT,
        tmux_workspace_window_name=None,
        namespace_epoch=1,
        workspace_window_id='@0',
        workspace_epoch=None,
        namespace_agent_panes=dict(PANES),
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
        readiness_recorder=recorder,
        deps=replace(
            start_flow_deps(),
            build_project_layout_plan_fn=lambda config, requested_agents=(), **kwargs: NS(
                target_agent_names=tuple(requested_agents)),
            prepare_start_agents_fn=prepared,
            start_agent_runtime_impl=start,
            tmux_backend_cls=Backend,
            inspect_project_namespace_pane_fn=lambda backend, pane_id, **kwargs: None,
            cleanup_project_tmux_orphans_by_socket_fn=lambda **kwargs: spared.update(
                kwargs['active_panes_by_socket']) or (),
            tmux_cleanup_history_store_cls=lambda paths: NS(append=lambda event: None),
        ),
    )
    return NS(summary=summary, spared=spared, killed=killed)


def test_an_unproven_wake_blocks_its_agent_alone_and_the_next_agent_starts(tmp_path):
    trace = []

    flow = _flow(tmp_path, {'alpha': wl.WorkerWakeUnproven(CODE, 'wake_receipt_missing'), 'beta': None}, trace=trace)

    assert trace == ['alpha', 'beta']
    summary = flow.summary
    assert summary.status == 'partial' and summary.started == ('beta',)
    assert [(item.agent_name, item.action, item.health) for item in summary.agent_results] == [
        ('alpha', 'blocked', 'blocked'), ('beta', 'launched', 'healthy')]
    blocked = summary.agent_results[0]
    assert (blocked.failure_reason, blocked.lifecycle_state, blocked.desired_state) == (CODE, 'stopped', 'stopped')
    assert (blocked.pane_id, blocked.runtime_ref, blocked.runtime_pid) == (None, None, None)  # nothing was bound
    assert 'wake_blocked:alpha:wake_receipt_missing' in summary.actions_taken
    assert summary.to_record()['status'] == 'partial'


def test_a_blocked_agent_keeps_its_topology_pane_unlike_a_degraded_one(tmp_path):
    flow = _flow(tmp_path, {'alpha': wl.WorkerWakeUnproven(CODE), 'beta': None}, trace=[])

    assert flow.spared[SOCKET] == ('%5', '%6')  # the blocked agent's slot stays its pane
    assert flow.killed == []


def test_the_rollout_is_ok_when_no_agent_stayed_blocked(tmp_path):
    flow = _flow(tmp_path, {'alpha': None, 'beta': None}, trace=[])

    assert flow.summary.status == 'ok' and flow.summary.started == ('alpha', 'beta')
    assert flow.summary.to_record()['status'] == 'ok'
    assert not any(action.startswith('wake_blocked:') for action in flow.summary.actions_taken)


@pytest.mark.parametrize('refusal', [
    wl.WorkerBusy('interactive_hibernation_active'),  # the same record, refused without the type
    wl.WorkerBusy('checkpoint_owner_changed'),
    wl.WorkerBusy('placeholder_unproven'),
    RuntimeError('launch failed'),
])
def test_every_other_refusal_still_aborts_the_rollout_before_the_next_agent(tmp_path, refusal):
    trace = []

    with pytest.raises(type(refusal)) as failed:
        _flow(tmp_path, {'alpha': refusal, 'beta': None}, trace=trace)

    assert failed.value is refusal and trace == ['alpha']


def test_a_refusal_after_a_launched_agent_still_reports_that_agent_with_it(tmp_path):
    refusal = wl.WorkerBusy('checkpoint_owner_changed')

    with pytest.raises(wl.WorkerBusy) as failed:
        _flow(tmp_path, {'alpha': None, 'beta': refusal}, trace=[])

    assert failed.value is refusal
    assert [item.agent_name for item in failed.value.ccb_startup_agent_results] == ['alpha']


def test_a_blocked_agent_keeps_the_requested_agents_ready_point_unreached(tmp_path):
    recorder = StartupReadinessRecorder(
        trace_id='trace_' + 'a' * 32,
        origin_ns=time.perf_counter_ns() - 1_000_000,
        attach_mode='no_attach',
        expected_daemon_generation=1,
        keeper_startup_id=None,
        points={},
    )

    _flow(tmp_path, {'alpha': wl.WorkerWakeUnproven(CODE), 'beta': None}, recorder=recorder, trace=[])

    points = recorder.to_record(startup_run_id=None, daemon_generation=1)['points']
    for name in ('T4_requested_agents_ready', 'T6_fully_warm'):
        assert (points[name]['status'], points[name]['source'], points[name]['agents']) == (
            'not_reached_at_rpc_return', 'ccbd_start_flow_agent_blocked', ['beta'])


@pytest.mark.parametrize('phase, reason', [('waking', 'wake_in_progress'), ('quiescing', 'sleep_in_progress')])
def test_a_mounted_retained_pane_mid_transition_is_left_to_its_owner_and_blocks_its_agent_alone(tmp_path, phase, reason):
    trace = []
    flow = _flow(tmp_path, {'alpha': wl.WorkerBusy('interactive_hibernation_active'), 'beta': None},
                 trace=trace, retained={'alpha': (phase, 'mounted')})
    record = tmp_path / 'agents' / 'alpha' / 'interactive-hibernation.json'

    assert trace == ['alpha', 'beta']
    summary = flow.summary
    assert summary.status == 'partial' and summary.started == ('beta',)
    assert [(item.agent_name, item.action) for item in summary.agent_results] == [('alpha', 'blocked'), ('beta', 'launched')]
    alpha = summary.agent_results[0]
    assert alpha.failure_reason == reason
    assert (alpha.desired_state, alpha.lifecycle_state, alpha.pane_id) == ('mounted', 'running', '%5')  # its own registry row
    assert f'retained_pane_busy:alpha:{reason}' in summary.actions_taken
    assert flow.spared[SOCKET] == ('%5', '%6') and flow.killed == []  # the pane is kept, never replaced
    assert json.loads(record.read_text(encoding='utf-8')) == {'phase': phase}  # the record stays the coordinator's alone


@pytest.mark.parametrize('kept', [('waking', 'stopped'), ('hibernated', 'mounted')])
def test_a_retained_pane_that_is_not_a_mounted_one_mid_transition_still_aborts_the_rollout(tmp_path, kept):
    trace = []

    with pytest.raises(wl.WorkerBusy) as failed:
        _flow(tmp_path, {'alpha': wl.WorkerBusy('interactive_hibernation_active'), 'beta': None},
              trace=trace, retained={'alpha': kept})

    assert failed.value.reason == 'interactive_hibernation_active' and trace == ['alpha']


# --- what the operator sees ------------------------------------------------------------------------

CONTEXT = NS(project=NS(project_root='/repo', project_id=PROJECT), paths=NS(ccbd_socket_path=SOCKET))
AGENT_RESULTS = [
    {'agent_name': 'alpha', 'action': 'blocked', 'health': 'blocked', 'failure_reason': 'wake_receipt_missing'},
    {'agent_name': 'beta', 'action': 'launched', 'health': 'healthy'},
]


def _cli_summary(payload):
    return _summary_from_start_payload(CONTEXT, payload, daemon_started=True, cleanup_summary_cls=None)


def test_the_cli_summary_carries_the_daemons_rollout_status_and_blocked_agents():
    partial = _cli_summary(dict(status='partial', started=['beta'], agent_results=AGENT_RESULTS))

    assert (partial.status, partial.started, partial.blocked_agents) == (
        'partial', ('beta',), {'alpha': 'wake_receipt_missing'})
    assert _cli_summary(dict(agent_results=AGENT_RESULTS)).status == 'partial'  # a daemon that sends no status
    plain = _cli_summary(dict(started=['alpha', 'beta']))
    assert (plain.status, plain.blocked_agents) == ('ok', {})


def test_headless_output_says_partial_and_names_each_blocked_agent():
    partial = render_start(NS(project_root='/repo', project_id=PROJECT, daemon_started=True, socket_path=SOCKET,
                              started=('beta',), status='partial', blocked_agents={'alpha': 'wake_receipt_missing'}))

    assert partial[:2] == ('start_status: partial', 'project: /repo')
    assert 'blocked_agent: name=alpha reason=wake_receipt_missing' in partial
    ok = render_start(NS(project_root='/repo', project_id=PROJECT, daemon_started=True, socket_path=SOCKET,
                         started=('alpha', 'beta'), status='ok', blocked_agents={}))
    assert ok[0] == 'start_status: ok' and not any(line.startswith('blocked_agent:') for line in ok)


class _Tty(StringIO):
    def isatty(self) -> bool:
        return True


def _start_services(summary, rendered):
    return NS(
        inspect_project_commands=lambda context: NS(required=False),
        start_agents=lambda *args, **kwargs: summary,
        render_start=lambda result: rendered.append(result) or ('start_status: ' + result.status,),
        write_lines=lambda stream, lines: stream.write('\n'.join(lines) + '\n'),
    )


def test_a_headless_start_reports_partial_and_exits_zero(monkeypatch):
    monkeypatch.setenv('CCB_NO_ATTACH', '1')
    out, rendered = StringIO(), []
    summary = NS(status='partial', blocked_agents={'alpha': 'wake_receipt_missing'})

    assert handlers_start.handle_start(CONTEXT, object(), out, _start_services(summary, rendered)) == 0

    assert rendered == [summary] and out.getvalue() == 'start_status: partial\n'


def test_an_interactive_start_names_the_blocked_agents_before_attaching(monkeypatch):
    attached, rendered = [], []
    monkeypatch.setattr(handlers_start, 'attach_started_project_namespace', lambda context: attached.append(context))
    monkeypatch.setattr(handlers_start.sys, 'stdin', _Tty())
    monkeypatch.setattr(handlers_start.sys, 'stderr', StringIO())
    monkeypatch.delenv('CCB_NO_ATTACH', raising=False)
    summary = NS(status='partial', blocked_agents={'alpha': 'wake_receipt_missing', 'gamma': ''})

    assert handlers_start.handle_start(CONTEXT, object(), _Tty(), _start_services(summary, rendered)) == 0

    assert attached == [CONTEXT] and rendered == []
    assert handlers_start.sys.stderr.getvalue() == (
        'Warning: ccb start is partial; blocked agents: alpha (wake_receipt_missing), gamma (unknown)\n')


def test_an_interactive_start_without_blocked_agents_attaches_silently(monkeypatch):
    attached = []
    monkeypatch.setattr(handlers_start, 'attach_started_project_namespace', lambda context: attached.append(context))
    monkeypatch.setattr(handlers_start.sys, 'stdin', _Tty())
    monkeypatch.setattr(handlers_start.sys, 'stderr', StringIO())
    monkeypatch.delenv('CCB_NO_ATTACH', raising=False)

    assert handlers_start.handle_start(CONTEXT, object(), _Tty(), _start_services(NS(status='ok'), [])) == 0

    assert attached == [CONTEXT] and handlers_start.sys.stderr.getvalue() == ''


def test_the_summary_rollout_status_follows_its_blocked_agents():
    launched = CcbdStartupAgentResult(agent_name='beta', provider='codex', action='launched', health='healthy',
                                      workspace_path='/ws')
    blocked = CcbdStartupAgentResult(agent_name='alpha', provider='codex', action='blocked', health='blocked',
                                     workspace_path='/ws', failure_reason=CODE)

    assert StartFlowSummary('/repo', PROJECT, ('beta',), SOCKET, agent_results=(launched,)).status == 'ok'
    assert StartFlowSummary('/repo', PROJECT, (), SOCKET, agent_results=(blocked,)).status == 'partial'
