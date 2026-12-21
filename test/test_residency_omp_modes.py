"""Dedicated OMP residency modes: selection, the cold first launch, retry, cancel and unknown answers."""
from __future__ import annotations

from dataclasses import replace
import json
import os
from pathlib import Path
import shlex
import socket
import sys
import threading
from types import SimpleNamespace as NS

import pytest

from ccbd.api_models import TargetKind
from ccbd.services.dispatcher_runtime.residency_runtime import workers as w
from ccbd.services.dispatcher_runtime.residency_runtime.coordinator import BackoffPolicy
from ccbd.services.dispatcher_runtime.residency_runtime.models import ResidencyReason
from provider_backends.omp import launcher
from provider_backends.omp import worker as worker_module
from provider_backends.omp.session import OMP_RESTART_SESSION_MARKER, never_used, resume_binding_for_launch
from provider_backends.residency import policy
from provider_core.pathing import session_filename_for_agent
from test_ccbd_residency import StubBudget, _ask, _attach, _dispatcher

IDLE = NS(reason=ResidencyReason.IDLE, pending_count=0, summary_drift=False)
COMMAND = ['omp', '--session-dir', '/example/sessions', '--resume', '/example/sessions/native.jsonl']
HELD = dict(session_id='native', session_path='/example', leaf_id='leaf')


@pytest.fixture(autouse=True)
def _interactive_host(monkeypatch):
    monkeypatch.delenv('CCB_OMP_EXECUTION_MODE', raising=False)


def _spec(env, **fields):
    return NS(**dict(dict(provider='omp', name='alpha', role=None, startup_args=(), provider_command_template=None,
                          runtime_mode='pane-backed', dispatch_disabled=False, env=env,
                          to_record=lambda: dict(env=env)), **fields))


# --- mode guards -----------------------------------------------------------------------------


@pytest.mark.parametrize('env,mode', [
    ({'CCB_RESIDENCY': 'auto'}, 'auto'), ({'CCB_RESIDENCY': ' Ondemand '}, 'ondemand'),
    ({'CCB_RESIDENCY': 'always', 'CCB_OMP_WORKER': '1'}, 'always'), ({'CCB_RESIDENCY': ''}, 'always'),
    ({'CCB_OMP_WORKER': '1'}, 'auto'), ({'CCB_OMP_WORKER': 'true'}, 'always'), ({}, 'always'),
])
def test_residency_mode_selects_the_worker_and_the_legacy_key_stays_auto(env, mode):
    spec = _spec(env)
    assert policy.mode(spec) == mode
    assert worker_module.enabled(spec) is (mode != 'always')


@pytest.mark.parametrize('fields,env', [
    (dict(name='frontdesk'), {'CCB_RESIDENCY': 'ondemand'}), (dict(role='frontdesk'), {'CCB_OMP_WORKER': '1'}),
    (dict(runtime_mode='external'), {'CCB_RESIDENCY': 'ondemand'}), (dict(dispatch_disabled=True), {'CCB_OMP_WORKER': '1'}),
    (dict(provider='pi'), {'CCB_RESIDENCY': 'ondemand'}), (dict(), {'CCB_OMP_WORKER': 'true'}),
])
def test_ineligible_agents_never_get_a_worker(fields, env):
    assert not worker_module.enabled(_spec(env, **fields))


def test_headless_execution_and_other_hosts_never_get_a_worker(monkeypatch):
    monkeypatch.setenv('CCB_OMP_EXECUTION_MODE', 'headless')
    assert not worker_module.enabled(_spec({'CCB_RESIDENCY': 'ondemand'}))
    monkeypatch.delenv('CCB_OMP_EXECUTION_MODE')
    monkeypatch.setattr(worker_module.sys, 'platform', 'darwin')
    assert not worker_module.enabled(_spec({'CCB_RESIDENCY': 'ondemand'}))
    assert not worker_module.enabled(_spec({'CCB_OMP_WORKER': '1'}))


def test_invalid_mode_is_a_config_error_everywhere(fx):
    spec = replace(fx.d._config.agents['omp'], env={'CCB_RESIDENCY': 'sometimes'})
    with pytest.raises(ValueError, match='CCB_RESIDENCY'):
        worker_module.enabled(spec)
    fx.d._config.agents['omp'] = spec
    assert w.selected(fx.d, 'omp') is False


def test_worker_signature_is_the_shared_policy_signature(fx):
    spec = fx.d._config.agents['omp']
    assert worker_module.signature(spec) == policy.signature(spec)


# --- worker protocol -------------------------------------------------------------------------


class FakeWorker(worker_module.Worker):
    """A worker whose child is a record: no PTY and no OMP."""

    def __init__(self, lease, command, *, cold):
        self.started = []
        super().__init__(lease, 'digest', command, cold=cold)

    def start(self, argv):
        self.started.append(list(argv))
        self.child = NS(pid=4242, poll=lambda: None)
        self.identity = (4242, 7)


def _worker(tmp_path, monkeypatch, command=COMMAND, *, cold=True):
    lease = tmp_path / 'lease.json'
    lease.write_text(json.dumps(dict(ccbd_pid=os.getpid(), mount_state='mounted', generation=3, project_id='proj')),
                     encoding='utf-8')
    monkeypatch.setenv('CCB_CALLER_ACTOR', 'alpha')
    monkeypatch.setenv('CCB_SESSION_ID', 'launch')
    monkeypatch.setenv('CCB_OMP_COMPOSER_SOCKET', str(tmp_path / 'editor.sock'))
    return FakeWorker(lease, list(command), cold=cold)


def _request(worker, **fields):
    """One authenticated daemon request; the answer is what the worker puts on the socket."""
    server, client = socket.socketpair()
    with server, client:
        server.settimeout(5)
        client.settimeout(5)

        def serve():
            try:
                worker_module.send(server, worker.handle(server))
            except (OSError, ValueError, KeyError, TypeError) as exc:
                worker_module.send(server, {'error': type(exc).__name__})

        threading.Thread(target=serve, daemon=True).start()
        request = dict(operation='status', actor='alpha', launch='launch', signature='digest', generation=3,
                       project_id='proj', cwd=os.getcwd())
        request.update(fields)
        worker_module.send(client, request)
        return worker_module.receive(client)


def _dead(worker):
    worker.child = NS(pid=4242, poll=lambda: 0)


def test_cold_worker_holds_no_child_until_the_daemon_wakes_it(tmp_path, monkeypatch):
    worker = _worker(tmp_path, monkeypatch)
    assert worker.child is None and worker.started == []
    assert _request(worker) == dict(phase='cold', child=None, born=None)


def test_cold_worker_refuses_a_checkpoint_and_every_other_transition(tmp_path, monkeypatch):
    worker = _worker(tmp_path, monkeypatch)
    assert _request(worker, operation='wake', checkpoint=dict(session_id='native')) == {'error': 'ValueError'}
    assert _request(worker, operation='publish', checkpoint=None, pid=4242) == {'error': 'ValueError'}
    assert _request(worker, operation='sleep', before={}, born=7, checkpoint={}) == {'error': 'ValueError'}
    assert _request(worker, operation='restart') == {'error': 'ValueError'}
    assert _request(worker, operation='held') == {'error': 'ValueError'}
    assert _request(worker, operation='cancel', session_id='native', runtime_instance_id='i',
                    request_id='r') == {'error': 'ProcessLookupError'}
    assert worker.phase == 'cold' and worker.started == []


@pytest.mark.parametrize('command', [COMMAND, COMMAND[:3]])
def test_first_launch_is_the_rendered_launch_command(tmp_path, monkeypatch, command):
    worker = _worker(tmp_path, monkeypatch, command)
    assert _request(worker, operation='wake', checkpoint=None) == dict(phase='waking', child=4242, born=7)
    assert worker.started == [command]
    assert _request(worker, operation='publish', checkpoint=None, pid=99) == {'error': 'ValueError'}
    assert worker.phase == 'waking'
    monkeypatch.setattr(worker, 'native', lambda operation, **fields: dict(state='idle', pid=4242))
    assert _request(worker, operation='publish', checkpoint=None, pid=4242) == dict(phase='resident', child=4242, born=7)
    assert _request(worker) == dict(phase='resident', child=4242, born=7, probe=dict(state='idle', pid=4242))
    assert worker.started == [command]


def test_auto_worker_still_starts_with_the_launch_command(tmp_path, monkeypatch):
    worker = _worker(tmp_path, monkeypatch, cold=False)
    assert worker.phase == 'resident' and worker.started == [COMMAND]


def test_failed_first_launch_leaves_the_worker_cold_for_the_next_demand(tmp_path, monkeypatch):
    worker = _worker(tmp_path, monkeypatch)

    def fail(argv):
        raise OSError('cannot start')

    monkeypatch.setattr(worker, 'start', fail)
    assert _request(worker, operation='wake', checkpoint=None) == {'error': 'OSError'}
    assert worker.phase == 'cold' and worker.child is None


def test_first_launch_that_ends_before_publish_is_opened_again(tmp_path, monkeypatch):
    worker = _worker(tmp_path, monkeypatch)
    _request(worker, operation='wake', checkpoint=None)
    _dead(worker)
    worker.settle_exit()
    assert worker.phase == 'cold' and worker.identity == (None, None)
    worker.settle_exit()
    assert worker.phase == 'cold'


def test_exiting_child_keeps_the_m5_rules(tmp_path, monkeypatch):
    worker = _worker(tmp_path, monkeypatch)
    worker.phase, worker.saved = 'waking', dict(session_id='native')
    _dead(worker)
    worker.settle_exit()
    assert worker.phase == 'hibernated'
    worker = _worker(tmp_path, monkeypatch, cold=False)
    _dead(worker)
    with pytest.raises(SystemExit):
        worker.settle_exit()


def test_held_checkpoint_is_answered_to_the_authenticated_daemon_and_never_in_status(tmp_path, monkeypatch):
    worker = _worker(tmp_path, monkeypatch)
    worker.phase, worker.saved, worker.identity = 'hibernated', dict(HELD), (4242, 7)
    _dead(worker)
    assert _request(worker, operation='held') == dict(phase='hibernated', child=4242, born=7, checkpoint=HELD)
    assert 'checkpoint' not in _request(worker)
    assert _request(worker, operation='held', signature='forged') == {'error': 'PermissionError'}
    worker.saved = None
    assert _request(worker, operation='held') == {'error': 'ValueError'}


def test_launch_arguments_carry_the_childless_start_and_its_mode_without_touching_the_legacy_command():
    assert worker_module.arguments(['lease', 'sig', '--ondemand', 'omp', '--x']) == ('lease', 'sig', ['omp', '--x'], True, 'ondemand')
    assert worker_module.arguments(['lease', 'sig', '--cold', 'omp', '--x']) == ('lease', 'sig', ['omp', '--x'], True, 'auto')
    assert worker_module.arguments(['lease', 'sig', 'omp', '--ondemand']) == ('lease', 'sig', ['omp', '--ondemand'], False, 'auto')


# --- launch ----------------------------------------------------------------------------------


def _launch(monkeypatch, tmp_path, env, *, status='fresh_no_binding', unused=None, **fields):
    """The OMP launcher around a recorded start command: no provider home, no extension, no tmux."""
    monkeypatch.setattr(launcher, 'provider_start_parts', lambda provider: ['omp'])
    monkeypatch.setattr(launcher, 'collab_enabled', lambda: False)
    monkeypatch.setattr(launcher, '_materialize_completion_extension', lambda *args, **kwargs: None)
    monkeypatch.setattr(launcher, '_materialize_terminal_overlay', lambda *args, **kwargs: None)
    monkeypatch.setattr(launcher, 'build_native_start_cmd', lambda *args, **kwargs: 'omp ' + OMP_RESTART_SESSION_MARKER)
    monkeypatch.setattr(launcher, 'build_native_session_payload', lambda *args, **kwargs: {})
    prepared = dict(omp_worker_lease=str(tmp_path / 'lease.json'), omp_state_dir=str(tmp_path), omp_resume_status=status)
    if unused is not None:
        prepared['omp_never_used'] = unused
    return _spec(env, **{**dict(name='demo'), **fields}), prepared


def _start_cmd(spec, prepared, *, restore=True):
    return launcher._build_start_cmd(launcher._launch_config(), NS(restore=restore), spec,
                                     Path(prepared['omp_worker_lease']).parent, 'launch', prepared_state=prepared)


@pytest.mark.parametrize('env,mode', [
    ({'CCB_RESIDENCY': 'ondemand'}, 'ondemand'), ({'CCB_RESIDENCY': 'auto'}, 'auto'), ({'CCB_OMP_WORKER': '1'}, 'auto'),
])
def test_worker_launch_records_its_mode_in_the_command_and_the_session(monkeypatch, tmp_path, env, mode):
    spec, prepared = _launch(monkeypatch, tmp_path, env)
    command = _start_cmd(spec, prepared)
    assert command == 'omp' and prepared['omp_worker_mode'] == mode
    assert prepared['omp_worker_signature'] == worker_module.signature(spec)
    script = Path(launcher.__file__).with_name('worker.py').resolve()
    worker = shlex.join([sys.executable, '-I', str(script), prepared['omp_worker_lease'], prepared['omp_worker_signature']])
    assert launcher._wrap_collab_command(command, prepared) == f"exec {worker}{' --ondemand' if mode == 'ondemand' else ''} omp"
    payload = launcher._build_session_payload(None, None, spec, None, tmp_path, tmp_path, '%1', 'marker', command, 'launch',
                                              prepared)
    assert payload['omp_worker_mode'] == mode
    assert payload['omp_worker_signature'] == prepared['omp_worker_signature']


def test_ondemand_launch_refuses_history_it_cannot_restore(monkeypatch, tmp_path):
    spec, prepared = _launch(monkeypatch, tmp_path, {'CCB_RESIDENCY': 'ondemand'}, status='fresh_native_session_missing')
    with pytest.raises(ValueError, match='exact session binding'):
        _start_cmd(spec, prepared)
    assert 'omp_worker_signature' not in prepared
    # auto keeps the M5 launch; an exact binding or a provably fresh one is allowed.
    spec, prepared = _launch(monkeypatch, tmp_path, {'CCB_RESIDENCY': 'auto'}, status='fresh_native_session_missing')
    assert _start_cmd(spec, prepared) == 'omp' and prepared['omp_worker_mode'] == 'auto'
    spec, prepared = _launch(monkeypatch, tmp_path, {'CCB_RESIDENCY': 'ondemand'}, status='exact_session_ready')
    prepared['omp_resume_session_path'] = '/example/sessions/native.jsonl'
    assert _start_cmd(spec, prepared) == 'omp --resume /example/sessions/native.jsonl'
    spec, prepared = _launch(monkeypatch, tmp_path, {'CCB_RESIDENCY': 'ondemand'},
                             status='fresh_no_current_session_observation')
    assert _start_cmd(spec, prepared) == 'omp' and prepared['omp_worker_mode'] == 'ondemand'


def test_protections_bind_an_explicit_mode_while_the_legacy_opt_in_keeps_its_refusal(monkeypatch, tmp_path):
    for fields in (dict(runtime_mode='external'), dict(name='frontdesk'), dict(dispatch_disabled=True)):
        spec, prepared = _launch(monkeypatch, tmp_path, {'CCB_RESIDENCY': 'ondemand'}, **fields)
        assert _start_cmd(spec, prepared) == 'omp' and 'omp_worker_signature' not in prepared
        spec, prepared = _launch(monkeypatch, tmp_path, {'CCB_OMP_WORKER': '1'}, **fields)
        with pytest.raises(ValueError, match='dedicated Linux OMP'):
            _start_cmd(spec, prepared)
    spec, prepared = _launch(monkeypatch, tmp_path, {'CCB_RESIDENCY': 'always', 'CCB_OMP_WORKER': '1'})
    assert _start_cmd(spec, prepared) == 'omp' and 'omp_worker_signature' not in prepared


def test_always_and_invalid_modes_keep_the_ordinary_launch(monkeypatch, tmp_path):
    spec, prepared = _launch(monkeypatch, tmp_path, {'CCB_RESIDENCY': 'always', 'CCB_OMP_WORKER': '1'})
    assert _start_cmd(spec, prepared) == 'omp' and 'omp_worker_signature' not in prepared
    spec, prepared = _launch(monkeypatch, tmp_path, {'CCB_RESIDENCY': 'sometimes'})
    with pytest.raises(ValueError, match='CCB_RESIDENCY'):
        _start_cmd(spec, prepared)


def test_launch_context_records_the_lease_for_every_worker_mode(monkeypatch, tmp_path):
    monkeypatch.setattr(launcher, 'prepare_native_launch_context', lambda *args, **kwargs: dict(omp_state_dir=str(tmp_path)))
    monkeypatch.setattr(launcher, 'resume_binding_for_launch', lambda *args, **kwargs: dict(omp_resume_status='fresh_no_binding'))
    context = NS(paths=NS(ccbd_lease_path=tmp_path / 'lease.json', ccb_dir=tmp_path), project=NS(project_id='proj'))
    for env, worker in (({'CCB_RESIDENCY': 'ondemand'}, True), ({'CCB_RESIDENCY': 'auto'}, True),
                        ({'CCB_OMP_WORKER': '1'}, True), ({'CCB_RESIDENCY': 'always'}, False), ({}, False)):
        payload = launcher.prepare_launch_context(context, _spec(env), NS(workspace_path=tmp_path), tmp_path, {})
        assert ('omp_worker_lease' in payload) is worker


# --- the implicit auto of a never-used Agent -------------------------------------------------


IMPLICIT = dict(implicit_residency=True, unused=True)


def test_implicit_auto_starts_a_never_used_agent_childless_and_keeps_its_mode(monkeypatch, tmp_path):
    spec, prepared = _launch(monkeypatch, tmp_path, {'CCB_RESIDENCY': 'auto'}, **IMPLICIT)
    assert _start_cmd(spec, prepared) == 'omp'
    assert prepared['omp_worker_mode'] == 'auto' and prepared['omp_worker_cold'] is True
    script = Path(launcher.__file__).with_name('worker.py').resolve()
    worker = shlex.join([sys.executable, '-I', str(script), prepared['omp_worker_lease'], prepared['omp_worker_signature'],
                         worker_module.COLD_AUTO_FLAG])
    assert launcher._wrap_collab_command('omp', prepared) == f'exec {worker} omp'
    payload = launcher._build_session_payload(None, None, spec, None, tmp_path, tmp_path, '%1', 'marker', 'omp', 'launch',
                                              prepared)
    assert payload['omp_worker_mode'] == 'auto' and payload['omp_worker_cold'] is True
    assert payload['omp_resume_status'] == 'fresh_no_binding' and 'omp_session_id' not in payload
    # The relaunch of a childless launch that never opened is as unused as the first launch was.
    spec, prepared = _launch(monkeypatch, tmp_path, {'CCB_RESIDENCY': 'auto'}, status='fresh_no_current_session_observation',
                             **IMPLICIT)
    assert _start_cmd(spec, prepared) == 'omp' and prepared['omp_worker_cold'] is True


@pytest.mark.parametrize('status', ['fresh_agent_mismatch', 'fresh_project_mismatch', 'fresh_work_dir_mismatch'])
def test_a_mismatch_only_says_nothing_can_be_restored_and_refuses_the_implicit_auto(monkeypatch, tmp_path, status):
    assert worker_module.cold_fresh(status)  # what ondemand accepts is not a proof that nothing was ever used
    spec, prepared = _launch(monkeypatch, tmp_path, {'CCB_RESIDENCY': 'auto'}, status=status, **IMPLICIT)
    with pytest.raises(ValueError, match='never-used'):
        _start_cmd(spec, prepared)
    assert 'omp_worker_signature' not in prepared
    # ondemand, and an auto the Agent asked for itself, keep their launches.
    spec, prepared = _launch(monkeypatch, tmp_path, {'CCB_RESIDENCY': 'ondemand'}, status=status)
    assert _start_cmd(spec, prepared) == 'omp' and prepared['omp_worker_mode'] == 'ondemand'
    spec, prepared = _launch(monkeypatch, tmp_path, {'CCB_RESIDENCY': 'auto'}, status=status, unused=True)
    assert _start_cmd(spec, prepared) == 'omp' and 'omp_worker_cold' not in prepared


@pytest.mark.parametrize('status,unused', [
    ('fresh_no_binding', False),  # a sidecar that cannot be read
    ('fresh_no_current_session_observation', None), ('fresh_observation_unavailable', True),
    ('fresh_native_session_missing', True),
])
def test_implicit_auto_refuses_a_record_that_proves_nothing(monkeypatch, tmp_path, status, unused):
    spec, prepared = _launch(monkeypatch, tmp_path, {'CCB_RESIDENCY': 'auto'}, status=status, unused=unused,
                             implicit_residency=True)
    with pytest.raises(ValueError, match='never-used'):
        _start_cmd(spec, prepared)
    assert 'omp_worker_signature' not in prepared and 'omp_worker_cold' not in prepared


@pytest.mark.parametrize('unused', [None, False])
def test_without_the_proof_of_prepare_launch_context_the_implicit_auto_opens_nothing(monkeypatch, tmp_path, unused):
    spec, prepared = _launch(monkeypatch, tmp_path, {'CCB_RESIDENCY': 'auto'}, unused=unused, implicit_residency=True)
    with pytest.raises(ValueError, match='never-used'):
        _start_cmd(spec, prepared)
    assert 'omp_worker_signature' not in prepared


@pytest.mark.parametrize('env,fields', [
    ({'CCB_RESIDENCY': 'auto'}, {}), ({'CCB_RESIDENCY': 'auto'}, dict(implicit_residency=False)),
    ({'CCB_OMP_WORKER': '1'}, {}), ({'CCB_RESIDENCY': 'ondemand'}, dict(implicit_residency=True)),
])
def test_an_auto_the_agent_asked_for_and_ondemand_keep_their_launch(monkeypatch, tmp_path, env, fields):
    spec, prepared = _launch(monkeypatch, tmp_path, env, unused=True, **fields)
    assert _start_cmd(spec, prepared) == 'omp' and 'omp_worker_cold' not in prepared
    assert prepared['omp_worker_mode'] == policy.mode(spec)


def test_implicit_auto_keeps_an_exact_session_and_a_disabled_restore_eager(monkeypatch, tmp_path):
    spec, prepared = _launch(monkeypatch, tmp_path, {'CCB_RESIDENCY': 'auto'}, status='exact_session_ready', **IMPLICIT)
    prepared['omp_resume_session_path'] = '/example/sessions/native.jsonl'
    assert _start_cmd(spec, prepared) == 'omp --resume /example/sessions/native.jsonl'
    assert prepared['omp_worker_mode'] == 'auto' and 'omp_worker_cold' not in prepared
    spec, prepared = _launch(monkeypatch, tmp_path, {'CCB_RESIDENCY': 'auto'}, **IMPLICIT)
    assert _start_cmd(spec, prepared, restore=False) == 'omp' and 'omp_worker_cold' not in prepared


def test_launch_context_proves_a_never_used_agent_only_by_an_absent_or_unopened_sidecar(monkeypatch, tmp_path):
    monkeypatch.setattr(launcher, 'prepare_native_launch_context', lambda *args, **kwargs: dict(omp_state_dir=str(tmp_path)))
    sidecar = tmp_path / session_filename_for_agent('omp', 'demo')
    events = tmp_path / 'events.jsonl'
    events.touch()

    def prepared():
        context = NS(paths=NS(ccbd_lease_path=tmp_path / 'lease.json', ccb_dir=tmp_path), project=NS(project_id='proj'))
        return launcher.prepare_launch_context(context, _spec({'CCB_RESIDENCY': 'auto'}, name='demo'),
                                               NS(workspace_path=tmp_path), tmp_path, {})

    assert prepared()['omp_never_used'] is True
    childless = dict(agent_name='demo', ccb_project_id='proj', work_dir=str(tmp_path), ccb_session_id='earlier',
                     omp_completion_event_log=str(events), omp_worker_signature='sig', omp_worker_mode='auto',
                     omp_worker_cold=True)
    for record, status, unused in [
        ('', 'fresh_no_binding', False), ('{', 'fresh_no_binding', False),  # unreadable: the status alone proves nothing
        (json.dumps(dict(agent_name='other')), 'fresh_agent_mismatch', False),
        (json.dumps(dict(childless, active=False)), 'fresh_agent_mismatch', False),
        (json.dumps(dict(childless, omp_worker_cold=False, omp_worker_mode='ondemand')),
         'fresh_no_current_session_observation', False),
        (json.dumps(dict(childless, omp_completion_event_log=str(tmp_path / 'gone.jsonl'))), 'fresh_observation_unavailable', False),
        (json.dumps(childless), 'fresh_no_current_session_observation', True),
    ]:
        sidecar.write_text(record, encoding='utf-8')
        payload = prepared()
        assert (payload['omp_resume_status'], payload['omp_never_used']) == (status, unused), record
    # A childless launch that did observe a session used the Agent, whatever became of the transcript.
    events.write_text(json.dumps(dict(schema_version=1, type='extension_ready', actor='demo', launch_session_id='earlier',
                                      runtime_instance_id='instance', omp_session_id='native',
                                      omp_session_path=str(tmp_path / 'gone.jsonl'))) + '\n', encoding='utf-8')
    assert prepared()['omp_never_used'] is False


@pytest.mark.parametrize('shape', ['symlink', 'directory'])
def test_a_sidecar_that_is_there_but_is_no_record_proves_nothing(tmp_path, shape):
    sidecar = tmp_path / session_filename_for_agent('omp', 'demo')
    assert never_used(sidecar, 'fresh_no_binding') is True
    if shape == 'symlink':
        target = tmp_path / 'elsewhere'
        target.write_text('{}', encoding='utf-8')
        sidecar.symlink_to(target)
    else:
        sidecar.mkdir()
    assert never_used(sidecar, 'fresh_no_binding') is False


# --- daemon ----------------------------------------------------------------------------------


@pytest.fixture
def fx(tmp_path, monkeypatch):
    d, ctx = _dispatcher(tmp_path / 'fx', 'omp')
    d._residency.close()
    d._config.agents['omp'] = replace(d._config.agents['omp'], env={'CCB_RESIDENCY': 'ondemand'})
    d._execution_service = NS(_starting={}, _polling={}, _active={}, _pending_replays={})
    clock = [0]
    owner = NS(_dispatcher=d, _closed=False, _monotonic=lambda: clock[0], _lock=threading.Lock())
    slot = w.WorkerSlot(owner, 'omp')
    monkeypatch.setattr(slot, 'guard', lambda *args: None)
    # A scripted pane worker: `target` is what Binding.first_launch() answers.
    pane = NS(phase='cold', target={}, calls=[], script=[], fail={}, tick=0, opened=dict(state='idle'),
              held=dict(HELD), answer=None, on_held=None, history='same')

    def status():
        if pane.phase == 'cold':
            return dict(phase='cold', child=None, born=None)
        if pane.phase == 'hibernated':
            return dict(phase='hibernated', child=10, born=555)
        probe = dict(residency_version=1, pid=10, runtime_instance_id='instance', session_id='native',
                     leaf_id='leaf', session_path='/example', activity_epoch=1, branch_generation=0)
        probe.update(pane.opened)
        return dict(phase=pane.phase, child=10, born=555, probe=probe)

    def call(op, *, commit=None, **fields):
        if commit:
            commit()
        pane.calls.append((op, fields))
        if op in pane.fail:
            raise ConnectionError(pane.fail[op])
        if op == 'status':
            clock[0] += pane.tick
            answer = pane.script.pop(0) if pane.script else status()
            # A scripted answer is the worker's real phase from then on.
            if isinstance(answer, dict) and 'phase' in answer:
                pane.phase = answer['phase']
            return answer
        if op == 'wake':
            pane.phase = 'waking'
            return dict(phase='waking', child=10, born=555)
        if op == 'held':
            if pane.on_held is not None:
                pane.on_held()
            if pane.answer is not None:
                return pane.answer
            return dict(phase='hibernated', child=10, born=555, checkpoint=dict(pane.held))
        if op == 'publish':
            pane.phase = 'resident'
            return dict(phase='resident', child=10, born=555)
        raise AssertionError(op)

    def checkpoint(probe):
        if pane.history == 'unreadable':
            raise OSError('session file unreadable')
        # The held checkpoint is checked as it is; a live probe is answered with what the worker holds.
        if set(probe) == {'session_id', 'session_path', 'leaf_id'}:
            return dict(probe, fingerprint='other') if pane.history != 'same' else dict(probe)
        return dict(pane.held)

    binding = NS(identity={'launch': 'launch'}, call=call, rt=d._registry.get('omp'), checkpoint=checkpoint,
                 first_launch=lambda: pane.target, ondemand=True, implicit_cold=False)
    monkeypatch.setattr(w, 'Binding', lambda dispatcher, name: binding)
    yield NS(d=d, ctx=ctx, slot=slot, pane=pane, binding=binding, clock=clock, owner=owner)
    d._residency.close()


def _head(f):
    f.d._execution_service = None
    job = f.d.submit(_ask(f.ctx, 'omp')).jobs[0]
    return job.job_id, NS(head=w.scan_demand(f.d, 'omp').head)


def _ops(f):
    return [op for op, _ in f.pane.calls]


BOOTSTRAPS = ('ondemand', 'implicit')


def _childless(f, kind):
    """The pane's launch: ``ondemand``, or the implicit ``auto`` of a never-used Agent, whose mode stays ``auto``."""
    f.binding.ondemand, f.binding.implicit_cold = kind == 'ondemand', kind == 'implicit'
    f.d._config.agents['omp'] = replace(f.d._config.agents['omp'], implicit_residency=kind == 'implicit',
                                        env={'CCB_RESIDENCY': 'ondemand' if kind == 'ondemand' else 'auto'})


@pytest.mark.parametrize('env,expected', [
    ({'CCB_RESIDENCY': 'ondemand'}, True), ({'CCB_RESIDENCY': 'auto'}, True), ({'CCB_OMP_WORKER': '1'}, True),
    ({'CCB_RESIDENCY': 'always', 'CCB_OMP_WORKER': '1'}, False), ({'CCB_RESIDENCY': 'sometimes'}, False), ({}, False),
])
def test_daemon_selects_the_worker_slot_by_mode(fx, env, expected):
    fx.d._config.agents['omp'] = replace(fx.d._config.agents['omp'], env=env)
    assert w.selected(fx.d, 'omp') is expected


def test_only_a_launch_that_started_childless_is_retained_without_a_slot(fx):
    sidecar = fx.d._layout.ccb_dir / session_filename_for_agent('omp', 'omp')
    assert w.retained(fx.d, 'omp') is False
    sidecar.parent.mkdir(parents=True, exist_ok=True)
    for mode, extra, expected in (('ondemand', {}, True), ('auto', {}, False), ('auto', dict(omp_worker_cold=True), True),
                                  ('auto', dict(omp_worker_cold='true'), False), ('auto', dict(omp_worker_cold=False), False)):
        sidecar.write_text(json.dumps(dict(ccb_session_id='l1', omp_worker_mode=mode, **extra)), encoding='utf-8')
        assert w.retained(fx.d, 'omp') is expected
    sidecar.write_text('{', encoding='utf-8')
    assert w.retained(fx.d, 'omp') is False
    fx.d._config.agents['omp'] = replace(fx.d._config.agents['omp'], provider='pi')
    assert w.retained(fx.d, 'omp') is False


def test_cold_pane_is_reported_and_never_opened_without_demand(fx):
    fx.slot.observe(IDLE)
    assert _ops(fx) == ['status']
    assert fx.slot.summary == dict(residency_state='cold', residency_reason=None)
    assert fx.slot.due(fx.clock[0] + 10_000) is False and fx.slot.ready is None


@pytest.mark.parametrize('kind', BOOTSTRAPS)
def test_first_task_opens_a_fresh_session_once_and_claims_exactly_that_job(fx, kind):
    _childless(fx, kind)
    job_id, obs = _head(fx)
    fx.slot.activate(obs)
    assert _ops(fx) == ['status', 'wake', 'status', 'publish']
    assert fx.pane.calls[1][1] == dict(checkpoint=None)
    assert fx.pane.calls[3][1] == dict(checkpoint=None, pid=10)
    ready = fx.slot.ready
    assert ready[1] == job_id and (ready[2], ready[3]) == (10, 555)
    assert fx.slot.summary['residency_state'] == 'resident' and not fx.slot.path.exists()


def test_fresh_session_claims_on_ingress_proof_before_it_is_persisted(fx):
    _, obs = _head(fx)
    fx.pane.opened = dict(state='blocked', reason='session_not_persisted', ingress_ready=True)
    fx.slot.activate(obs)
    assert 'publish' in _ops(fx) and fx.slot.ready is not None


def test_first_task_restores_exactly_the_bound_session(fx):
    _, obs = _head(fx)
    fx.pane.target = dict(session_id='native', session_path='/example')
    fx.slot.activate(obs)
    assert 'publish' in _ops(fx) and fx.slot.ready is not None
    fx.pane.target, fx.pane.phase = dict(session_id='earlier', session_path='/example'), 'cold'
    fx.slot.ready, fx.pane.calls = None, []
    with pytest.raises(w.Blocked, match='resume_mismatch'):
        fx.slot.activate(obs)
    assert 'publish' not in _ops(fx) and fx.slot.ready is None


@pytest.mark.parametrize('kind', BOOTSTRAPS)
def test_history_that_cannot_be_restored_keeps_the_queue_pending(fx, kind):
    _childless(fx, kind)
    job_id, obs = _head(fx)
    fx.pane.target = None
    with pytest.raises(w.Blocked, match='history_without_checkpoint'):
        fx.slot.activate(obs)
    assert _ops(fx) == ['status'] and fx.slot.ready is None
    assert fx.slot.summary == dict(residency_state='wake_blocked', residency_reason='history_without_checkpoint')
    assert job_id in fx.d._state.queued_items_for(TargetKind.AGENT, 'omp')


def test_refused_wake_is_retried_by_the_next_demand(fx):
    _, obs = _head(fx)
    fx.pane.fail['wake'] = 'denied'
    with pytest.raises(ConnectionError):
        fx.slot.activate(obs)
    assert fx.slot.summary['residency_state'] == 'wake_blocked' and fx.slot.ready is None
    fx.pane.fail.clear()
    fx.slot.activate(obs)
    assert _ops(fx) == ['status', 'wake', 'status', 'wake', 'status', 'publish'] and fx.slot.ready is not None


def test_first_launch_that_ends_before_publish_is_opened_again(fx):
    _, obs = _head(fx)
    # Answer 1 selects the cold launch. Answer 2, read while waiting after the
    # wake, reports that the child ended and settles the worker back to cold.
    fx.pane.script = [dict(phase='cold', child=None, born=None)] * 2
    with pytest.raises(w.Blocked, match='wake_failed'):
        fx.slot.activate(obs)
    assert _ops(fx) == ['status', 'wake', 'status'] and fx.slot.ready is None
    fx.slot.activate(obs)
    assert _ops(fx) == ['status', 'wake', 'status', 'status', 'wake', 'status', 'publish']
    assert fx.slot.ready is not None


def test_first_launch_that_stays_unready_is_never_claimed_and_is_retried(fx):
    _, obs = _head(fx)
    fx.pane.tick, fx.pane.opened = 31, dict(state='blocked', reason='binding_unavailable', ingress_ready=False)
    with pytest.raises(w.Blocked, match='native_not_ready'):
        fx.slot.activate(obs)
    assert 'publish' not in _ops(fx) and fx.slot.ready is None
    fx.pane.opened = dict(state='idle')
    fx.slot.activate(obs)
    # The instance an earlier attempt left opening is waited for, never woken twice.
    assert _ops(fx).count('wake') == 1 and 'publish' in _ops(fx) and fx.slot.ready is not None


@pytest.mark.parametrize('kind', BOOTSTRAPS)
def test_demand_cancelled_after_the_wake_settles_without_a_claim(fx, monkeypatch, kind):
    _childless(fx, kind)
    fx.pane.phase = 'waking'
    fx.binding.rt = replace(fx.binding.rt, dispatch_idle_since='2026-01-01T00:00:00+00:00')
    monkeypatch.setattr(w.resolve_stores(fx.d).mailbox, 'load', lambda name: NS(
        queue_depth=0, pending_reply_count=0, active_inbound_event_id=None, head_inbound_event_id=None))
    fx.slot.observe(IDLE)
    assert _ops(fx) == ['status', 'publish'] and fx.pane.calls[1][1] == dict(checkpoint=None, pid=10)
    assert fx.slot.summary == dict(residency_state='resident', residency_reason=None)
    assert fx.slot.ready is None and not fx.slot.path.exists()


@pytest.mark.parametrize('answer', [dict(phase='sleeping', child=10, born=555), dict(child=None), 'unknown'])
def test_unknown_worker_answer_never_wakes_or_claims(fx, answer):
    _, obs = _head(fx)
    fx.pane.script = [answer]
    with pytest.raises(Exception):
        fx.slot.activate(obs)
    assert 'wake' not in _ops(fx) and fx.slot.ready is None
    assert fx.slot.summary['residency_state'] == 'wake_blocked'


# --- a childless pane at its first wake ------------------------------------------------------


@pytest.mark.parametrize('kind', BOOTSTRAPS)
def test_manual_wake_opens_a_childless_pane_only_at_rest_and_claims_nothing(fx, monkeypatch, kind):
    _childless(fx, kind)
    fx.binding.rt = replace(fx.binding.rt, dispatch_idle_since='2026-01-01T00:00:00+00:00')
    monkeypatch.setattr(w.resolve_stores(fx.d).mailbox, 'load', lambda name: NS(
        queue_depth=0, pending_reply_count=0, active_inbound_event_id=None, head_inbound_event_id=None))
    fx.slot.activate(None)
    assert _ops(fx) == ['status', 'wake', 'status', 'publish']
    assert fx.pane.calls[1][1] == dict(checkpoint=None) and fx.pane.calls[3][1] == dict(checkpoint=None, pid=10)
    assert fx.slot.summary == dict(residency_state='resident', residency_reason=None)
    assert fx.slot.ready is None and not fx.slot.path.exists()


@pytest.mark.parametrize('kind', BOOTSTRAPS)
def test_manual_wake_never_opens_a_childless_pane_while_a_task_is_pending(fx, kind):
    _childless(fx, kind)
    _head(fx)
    with pytest.raises(w.Blocked, match='dispatch_busy'):
        fx.slot.activate(None)
    assert _ops(fx) == ['status'] and fx.slot.ready is None


def _cold_pane(root, **changes):
    """What ``Binding.first_launch`` reads of a childless launch: its sidecar, its own event log, its restore flag."""
    root.mkdir(parents=True, exist_ok=True)
    work, log = root / 'work', root / 'events.jsonl'
    work.mkdir(exist_ok=True)
    log.touch()
    data = dict(agent_name='omp', ccb_project_id='proj', work_dir=str(work), ccb_session_id='launch',
                omp_session_dir=str(root), omp_completion_event_log=str(log), omp_restore_enabled=True,
                omp_worker_signature='sig', omp_worker_mode='auto', omp_worker_cold=True)
    data.update(changes)
    sidecar = root / session_filename_for_agent('omp', 'omp')
    sidecar.write_text(json.dumps(data), encoding='utf-8')
    return NS(restore=True, session=sidecar, name='omp', rt=NS(project_id='proj'), workspace=str(work), sessions=root,
              ondemand=False, implicit_cold=True), log


def _binding_status(b):
    return resume_binding_for_launch(b.session, agent_name=b.name, project_id=b.rt.project_id,
                                     work_dir=Path(b.workspace), session_dir=b.sessions)['omp_resume_status']


@pytest.mark.parametrize('kind', BOOTSTRAPS)
def test_a_pane_whose_own_launch_observed_nothing_opens_a_fresh_session_and_one_that_cannot_be_read_opens_nothing(
        tmp_path, kind):
    b, log = _cold_pane(tmp_path / kind)
    b.ondemand, b.implicit_cold = kind == 'ondemand', kind == 'implicit'
    assert _binding_status(b) == worker_module.NEVER_OPENED and w.Binding.first_launch(b) == {}
    log.unlink()
    assert _binding_status(b) == 'fresh_observation_unavailable' and w.Binding.first_launch(b) is None


@pytest.mark.parametrize('changes', [
    dict(agent_name='other'), dict(ccb_project_id='other'), dict(work_dir='/elsewhere'), dict(active=False),
])
def test_the_implicit_auto_never_opens_fresh_over_a_record_that_is_not_its_own(tmp_path, changes):
    b, _ = _cold_pane(tmp_path, **changes)
    assert worker_module.cold_fresh(_binding_status(b)) and w.Binding.first_launch(b) is None
    b.ondemand, b.implicit_cold = True, False
    assert w.Binding.first_launch(b) == {}  # ondemand keeps its own rule


def test_an_unreadable_sidecar_never_opens_a_fresh_session_for_the_implicit_auto(tmp_path):
    b, _ = _cold_pane(tmp_path)
    b.session.write_text('{', encoding='utf-8')
    assert _binding_status(b) == 'fresh_no_binding' and w.Binding.first_launch(b) is None


def test_a_session_the_childless_pane_did_open_is_named_exactly_or_left_pending(tmp_path):
    b, log = _cold_pane(tmp_path)
    native = tmp_path / 'native.jsonl'
    native.write_text(json.dumps(dict(type='session', id='native', cwd=b.workspace)) + '\n', encoding='utf-8')
    log.write_text(json.dumps(dict(schema_version=1, type='extension_ready', actor='omp', launch_session_id='launch',
                                   runtime_instance_id='instance', omp_session_id='native',
                                   omp_session_path=str(native))) + '\n', encoding='utf-8')
    assert _binding_status(b) == 'exact_session_ready'
    assert w.Binding.first_launch(b) == dict(session_id='native', session_path=str(native))
    native.unlink()
    assert w.Binding.first_launch(b) is None  # observed, but gone: history that cannot be restored stays pending


# --- a settled worker whose daemon record is gone --------------------------------------------


def _settled(fx):
    """A pane a lifecycle path settled: hibernated, childless, its daemon record dropped."""
    fx.pane.phase, fx.pane.calls = 'hibernated', []
    return fx.slot.path


def test_settled_worker_is_adopted_by_an_observation_and_never_woken(fx):
    record = _settled(fx)
    fx.slot.observe(IDLE)
    assert _ops(fx) == ['status', 'held']
    assert json.loads(record.read_text(encoding='utf-8')) == dict(
        binding=fx.binding.identity, phase='hibernated', checkpoint=HELD, previous=None)
    assert fx.slot.summary == dict(residency_state='hibernated', residency_reason=None)
    assert fx.slot.due(fx.clock[0] + 10_000) is False and fx.slot.ready is None


def test_adopted_worker_wakes_for_demand_with_its_own_checkpoint(fx):
    record = _settled(fx)
    fx.slot.observe(IDLE)
    job_id, obs = _head(fx)
    fx.slot.activate(obs)
    assert _ops(fx) == ['status', 'held', 'status', 'wake', 'status', 'publish']
    assert fx.pane.calls[3][1] == dict(checkpoint=HELD)
    assert fx.pane.calls[5][1] == dict(checkpoint=HELD, pid=10)
    assert fx.slot.ready[1] == job_id and not record.exists()


def test_fresh_slot_takes_over_an_adopted_record(fx, monkeypatch):
    record = _settled(fx)
    fx.slot.observe(IDLE)
    fresh = w.WorkerSlot(fx.owner, 'omp')
    monkeypatch.setattr(fresh, 'guard', lambda *args: None)
    job_id, obs = _head(fx)
    fresh.activate(obs)
    assert _ops(fx) == ['status', 'held', 'status', 'wake', 'status', 'publish']
    assert fresh.ready[1] == job_id and not record.exists()


def test_fresh_slot_adopts_a_record_less_worker_when_demand_arrives(fx, monkeypatch):
    record = _settled(fx)
    fresh = w.WorkerSlot(fx.owner, 'omp')
    monkeypatch.setattr(fresh, 'guard', lambda *args: None)
    job_id, obs = _head(fx)
    fresh.activate(obs)
    assert _ops(fx) == ['status', 'held', 'wake', 'status', 'publish']
    assert fresh.ready[1] == job_id and not record.exists()


@pytest.mark.parametrize('text,reason', [
    (json.dumps(dict(binding=dict(launch='earlier'), phase='hibernated', checkpoint=HELD, previous=None)),
     'checkpoint_owner_changed'),
    ('{', 'JSONDecodeError'),
])
def test_foreign_or_corrupt_record_is_neither_adopted_nor_overwritten(fx, text, reason):
    record = _settled(fx)
    record.parent.mkdir(parents=True, exist_ok=True)
    record.write_text(text, encoding='utf-8')
    fx.slot.observe(IDLE)
    assert _ops(fx) == [] and fx.slot.summary['residency_reason'] == reason
    assert record.read_text(encoding='utf-8') == text


@pytest.mark.parametrize('answer,reason', [
    (dict(phase='waking', child=10, born=555, checkpoint=HELD), 'not_hibernated'),
    (dict(phase='hibernated', child=10, born=555), 'checkpoint_invalid'),
    (dict(phase='hibernated', child=10, born=555, checkpoint=dict(HELD, leaf_id='')), 'checkpoint_invalid'),
])
def test_answer_that_is_not_a_hibernated_checkpoint_never_adopts(fx, answer, reason):
    record = _settled(fx)
    fx.pane.answer = answer
    _, obs = _head(fx)
    with pytest.raises(w.Blocked, match=reason):
        fx.slot.activate(obs)
    assert 'wake' not in _ops(fx) and fx.slot.ready is None and not record.exists()


@pytest.mark.parametrize('damage,reason', [
    ('refused', 'ConnectionError'), ('history', 'history_changed'), ('unreadable', 'history_changed'),
])
def test_checkpoint_that_is_refused_or_disagrees_with_the_history_never_adopts(fx, damage, reason):
    record = _settled(fx)
    if damage == 'refused':
        fx.pane.fail['held'] = 'denied'
    else:
        fx.pane.history = damage
    _, obs = _head(fx)
    with pytest.raises((w.Blocked, ConnectionError)):
        fx.slot.activate(obs)
    assert _ops(fx)[:2] == ['status', 'held'] and 'wake' not in _ops(fx)
    assert fx.slot.summary == dict(residency_state='wake_blocked', residency_reason=reason)
    assert fx.slot.ready is None and not record.exists()


def test_record_that_appears_during_adoption_is_never_overwritten(fx):
    _settled(fx)
    foreign = json.dumps(dict(binding=dict(launch='earlier'), phase='hibernated', checkpoint=HELD, previous=None))

    def appears():
        fx.slot.path.parent.mkdir(parents=True, exist_ok=True)
        fx.slot.path.write_text(foreign, encoding='utf-8')

    fx.pane.on_held = appears
    _, obs = _head(fx)
    with pytest.raises(w.Blocked, match='checkpoint_owner_changed'):
        fx.slot.activate(obs)
    assert 'wake' not in _ops(fx) and fx.slot.path.read_text(encoding='utf-8') == foreign


def test_only_a_hibernated_worker_without_a_record_is_adopted(fx):
    _settled(fx)
    fx.pane.phase = 'quiescing'
    _, obs = _head(fx)
    with pytest.raises(w.Blocked, match='missing_checkpoint'):
        fx.slot.activate(obs)
    assert 'held' not in _ops(fx) and 'wake' not in _ops(fx) and fx.slot.ready is None


def test_history_that_changed_after_the_checkpoint_was_sealed_is_refused_by_the_real_check(fx, tmp_path):
    """The production checkpoint function over a real transcript, not the scripted binding."""
    from provider_backends.omp.checkpoint import checkpoint as native_checkpoint
    from test_omp_checkpoint import SID, _append, _conversation, _marker, _message, _write

    work, root = tmp_path / 'work', tmp_path / 'sessions'
    work.mkdir()
    root.mkdir()
    path = root / f'2026-12-15T10-00-00-000Z_{SID}.jsonl'
    _write(path, *_conversation(NS(work=work)))
    sealed = native_checkpoint(dict(session_id=SID, leaf_id='aaa00002', session_path=str(path)),
                               work_dir=work, session_dir=root)
    fx.binding.checkpoint = lambda probe: native_checkpoint(probe, work_dir=work, session_dir=root)
    fx.pane.held = dict(sealed)
    fx.pane.opened = dict(state='idle', session_id=SID, session_path=str(path), leaf_id='aaa00002')
    record = _settled(fx)
    _, obs = _head(fx)
    # The transcript grew after the checkpoint was sealed: what the worker holds no longer names it.
    _append(path, _marker('aaa00003', 'aaa00002', 'session_exit'),
            _marker('aaa00004', 'aaa00003', 'session_activation'),
            _message('aaa00005', 'aaa00004', 'user', 'one more turn'))
    with pytest.raises(w.Blocked, match='history_changed'):
        fx.slot.activate(obs)
    assert 'held' in _ops(fx) and 'wake' not in _ops(fx) and fx.slot.ready is None and not record.exists()
    # The transcript the checkpoint was sealed from is adopted, then woken.
    _write(path, *_conversation(NS(work=work)))
    fx.slot.activate(obs)
    assert 'wake' in _ops(fx) and fx.slot.ready is not None and not record.exists()


@pytest.mark.parametrize('kind', BOOTSTRAPS)
def test_coordinator_wakes_a_cold_pane_for_the_queue_head(fx, monkeypatch, kind):
    _childless(fx, kind)
    job_id, _ = _head(fx)
    coordinator, executor = _attach(fx.d, host_budget=StubBudget(), project_budget=StubBudget(),
                                    backoff=BackoffPolicy(max_failures=1))
    worker = coordinator._workers['omp']
    monkeypatch.setattr(worker, 'guard', lambda *args: None)
    coordinator.reconcile()
    executor.run_all()
    assert isinstance(worker, w.WorkerSlot) and worker.ready[1] == job_id
    assert _ops(fx) == ['status', 'wake', 'status', 'publish']


def test_unselected_ondemand_pane_is_never_claimed_as_an_ordinary_pane(fx):
    fx.d._config.agents['omp'] = replace(fx.d._config.agents['omp'], env={'CCB_RESIDENCY': 'always'})
    coordinator, _ = _attach(fx.d)
    assert coordinator._workers == {} and coordinator.can_claim('omp') is True
    sidecar = fx.d._layout.ccb_dir / session_filename_for_agent('omp', 'omp')
    sidecar.parent.mkdir(parents=True, exist_ok=True)
    sidecar.write_text(json.dumps(dict(ccb_session_id='l1', omp_worker_signature='sig', omp_worker_mode='ondemand')),
                       encoding='utf-8')
    assert coordinator.can_claim('omp') is False
