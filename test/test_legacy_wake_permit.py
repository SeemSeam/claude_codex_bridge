"""One candidate-local manifest lets exactly one named start carry a legacy Codex wake record."""
from __future__ import annotations

from dataclasses import replace
import hashlib
import json
import os
import threading
import time
from types import SimpleNamespace as NS

import pytest

from agents.models import AgentState
from ccbd import legacy_wake_permit as lwp
from ccbd.handlers import start as start_handler
from ccbd.interactive_hibernation import record_path
from ccbd.models import CcbdStartupAgentResult, MountState
from ccbd.start_flow import _deps as start_flow_deps
from ccbd.start_flow_runtime.service import run_start_flow
from ccbd.startup_fence import ExpectedStartupFence
from provider_backends.residency import wake_receipt
from provider_core.pathing import session_filename_for_agent

PROJECT = 'proj-legacy'
AGENT, OTHER = 'agent1', 'beta'
BOOT = '0199aaaa-bbbb-4ccc-8ddd-eeeeffff0001'
BUILD = 'local-8.8.2-wake-fix.QkwpHP'
LAUNCH = 'ccb-agent1-0123456789ab'
SESSION = '01990000-1111-7222-8333-444455556666'
NONCE = 'a' * 32
GRANTED_REPORT = {'status': 'granted', 'agent': AGENT, 'reason': None, 'nonce': NONCE}


class _RecordingLock:
    """A stand-in for the dispatcher's re-entrant chain lock that tells whether it is held."""

    def __init__(self):
        self._lock = threading.RLock()
        self.depth = 0

    def __enter__(self):
        self._lock.acquire()
        self.depth += 1

    def __exit__(self, *exc):
        self.depth -= 1
        self._lock.release()


def _write(path, data, mode=0o600):
    path.write_bytes(data if isinstance(data, bytes) else json.dumps(data).encode('utf-8'))
    path.chmod(mode)


def _saved(**extra):
    saved = dict(phase='waking',
                binding=dict(project_id=PROJECT, agent=AGENT, provider='codex', pane='%2', socket='/tmp/x.sock',
                             launch=LAUNCH, cwd='/ws', signature='sig'),
                checkpoint=dict(session_id=SESSION, session_path='/ws/rollout.jsonl'),
                frame=dict(cols=10, rows=1, screen='x\n', exit_format=None),
               ancestry=[[100, 222714313]], terminal_pid=99, sleep_pane_pid=99)
    saved.update(extra)
    return saved


@pytest.fixture
def rig(tmp_path, monkeypatch):
    """A daemon mounted at generation 38 that names a legacy waking record of ``agent1``."""
    releases = tmp_path / 'releases'
    release = releases / BUILD
    release.mkdir(parents=True)
    release.chmod(0o700)
    releases.chmod(0o775)  # an ancestor may be shared; only the release directory itself is trusted
    monkeypatch.setattr(lwp, 'RELEASE_ROOT', release)
    monkeypatch.setattr(wake_receipt, 'boot_id', lambda: BOOT)
    ccb = tmp_path / 'project' / '.ccb'
    (ccb / 'agents' / AGENT).mkdir(parents=True)
    layout = NS(project_id=PROJECT, ccb_dir=ccb, agent_dir=lambda name: ccb / 'agents' / name,
                ccbd_socket_path=tmp_path / 'project' / 'ccbd.sock')
    runtime = NS(agent_name=AGENT, project_id=PROJECT, provider='codex', workspace_path=str(tmp_path / 'project'),
                 state=AgentState.STOPPED, desired_state='stopped', queue_depth=0)
    registry = NS(get=lambda name: runtime if name == AGENT else None, spec_for=lambda name: NS(provider='codex'))
    lease = NS(project_id=PROJECT, generation=38, ccbd_pid=os.getpid(), daemon_instance_id='inst-38',
               socket_path=str(layout.ccbd_socket_path), mount_state=MountState.MOUNTED, boot_id=BOOT)
    lock = _RecordingLock()
    dispatcher = NS(_chain_transition_lock=lock,
                    queue=lambda target: {'agent': {'queue_depth': 0, 'pending_reply_count': 0,
                                                    'active_inbound_event_id': None}},
                    _state=NS(active_job=lambda name: None),
                    _message_bureau=NS(pending_callback_edges=lambda: ()))
    app = NS(project_id=PROJECT, pid=os.getpid(), daemon_instance_id='inst-38', lease=lease,
             expected_startup_fence=ExpectedStartupFence(startup_id='f' * 32, generation=38),
             mount_manager=NS(load_state=lambda: lease), registry=registry, dispatcher=dispatcher, paths=layout,
             start_maintenance_lock=threading.Lock())
    record = record_path(layout, AGENT)
    _write(record, _saved())
    _write(ccb / session_filename_for_agent('codex', AGENT),
           dict(agent_name=AGENT, ccb_session_id=LAUNCH, codex_session_id=SESSION))
    return NS(app=app, release=release, manifest=release / lwp.MANIFEST_NAME,
              spent=release / f'{lwp.MANIFEST_NAME}.spent.{NONCE}', record=record, layout=layout, lock=lock,
              runtime=runtime, dispatcher=dispatcher, lease=lease)


def _manifest(rig, **changes):
    """Provision the manifest an installer would write for this record, with ``changes`` applied."""
    data = dict(schema=1, candidate_build_id=BUILD, project_id=PROJECT, agent=AGENT, provider='codex',
                launch=LAUNCH, session_id=SESSION, record_sha256=hashlib.sha256(rig.record.read_bytes()).hexdigest(),
                old_generation=37, expected_generation=38, boot_id=BOOT, lower_ticks=222714313, upper_ticks=222714400,
                expiry_boottime=time.clock_gettime(time.CLOCK_BOOTTIME) + 3600, nonce=NONCE)
    data.update(changes)
    _write(rig.manifest, data)
    return data


def _claim(rig, names=(AGENT,)):
    with lwp.migration_context(rig.app, names) as claim:
        assert lwp.current_permit() is None
        return claim


# --- selection ------------------------------------------------------------------------------------


def test_without_a_manifest_nothing_is_claimed_and_no_lock_is_taken(rig):
    assert not any(rig.release.iterdir())

    with lwp.migration_context(rig.app, (AGENT,)) as claim:
        assert (claim.status, claim.permit, claim.report) == ('absent', None, None)
        assert lwp.current_permit() is None and rig.lock.depth == 0

    assert lwp.current_permit() is None


def test_a_matching_named_start_spends_the_manifest_and_holds_the_permit_only_while_it_runs(rig):
    data = _manifest(rig)

    with lwp.migration_context(rig.app, (AGENT,)) as claim:
        assert (claim.status, claim.report) == ('granted', GRANTED_REPORT)
        assert lwp.current_permit() is claim.permit
        assert claim.permit == data and set(claim.permit) == lwp.FIELDS  # exact fields, typed as provisioned
        assert rig.lock.depth == 1  # the dispatcher's own chain lock is held through the restore
        assert not rig.manifest.exists() and rig.spent.exists()  # spent by a same-directory rename
        assert json.loads(rig.spent.read_bytes()) == data

    assert lwp.current_permit() is None and rig.lock.depth == 0


@pytest.mark.parametrize('names', [(), (AGENT, OTHER), (OTHER,), ('unknown-agent',), (AGENT, AGENT)])
def test_no_start_but_the_exact_named_one_selects_or_consumes_the_manifest(rig, names):
    _manifest(rig)

    claim = _claim(rig, names)

    assert (claim.status, claim.report) == ('absent', None)
    assert rig.manifest.exists() and not rig.spent.exists()


def test_a_manifest_for_another_project_is_left_to_that_project(rig):
    _manifest(rig, project_id='proj-other')

    assert _claim(rig).status == 'absent'
    assert rig.manifest.exists() and not rig.spent.exists()


def test_the_permit_is_reset_when_the_restore_fails_and_stays_spent(rig):
    _manifest(rig)

    with pytest.raises(RuntimeError, match='launch failed'):
        with lwp.migration_context(rig.app, (AGENT,)) as claim:
            assert claim.status == 'granted'
            raise RuntimeError('launch failed')

    assert lwp.current_permit() is None and rig.lock.depth == 0 and not rig.manifest.exists()


def test_a_spent_nonce_is_never_granted_again_and_its_marker_is_kept(rig):
    _manifest(rig)
    with lwp.migration_context(rig.app, (AGENT,)) as first:
        assert first.status == 'granted'
    marker = rig.spent.read_bytes()

    _manifest(rig)  # the very same permit provisioned a second time
    claim = _claim(rig)

    assert (claim.status, claim.reason) == ('refused', 'permit_replayed')
    assert rig.manifest.exists() and rig.spent.read_bytes() == marker


def test_without_the_real_chain_lock_nothing_is_claimed(rig):
    _manifest(rig)
    rig.app.dispatcher = NS()

    claim = _claim(rig)

    assert (claim.status, claim.reason) == ('refused', 'dispatcher_unknown')
    assert rig.manifest.exists() and not rig.spent.exists()


# --- what a permit must match ----------------------------------------------------------------------


@pytest.mark.parametrize('changes, reason', [
    ({'record_sha256': '0' * 64}, 'record_changed'),
    ({'launch': 'ccb-agent1-ffffffffffff'}, 'record_scope_mismatch'),
    ({'session_id': '01990000-1111-7222-8333-444455557777'}, 'session_mismatch'),
    ({'candidate_build_id': 'local-other.XXXXXX'}, 'candidate_mismatch'),
    ({'expected_generation': 39, 'old_generation': 38}, 'startup_fence_mismatch'),
    ({'boot_id': '0199aaaa-bbbb-4ccc-8ddd-eeeeffff0002'}, 'boot_changed'),
    ({'expiry_boottime': 1.0}, 'permit_expired'),
    ({'provider': 'claude'}, 'provider_unsupported'),
])
def test_a_permit_that_does_not_match_the_daemon_or_the_record_is_refused_and_consumed(rig, changes, reason):
    _manifest(rig, **changes)

    claim = _claim(rig)

    assert (claim.status, claim.reason, claim.nonce) == ('refused', reason, NONCE)
    assert not rig.manifest.exists() and rig.spent.exists()


@pytest.mark.parametrize('changes, reason', [
    ({'schema': 2}, 'manifest_schema'),
    ({'expected_generation': 40}, 'generation_not_next'),
    ({'nonce': 'f' * 31}, 'manifest_invalid'),
    ({'lower_ticks': 10, 'upper_ticks': 5}, 'window_invalid'),
    ({'old_generation': True}, 'manifest_invalid'),
    ({'expiry_boottime': 'soon'}, 'manifest_invalid'),
    ({'agent': 'has space'}, 'manifest_invalid'),
])
def test_a_malformed_manifest_is_refused_and_never_touched(rig, changes, reason):
    _manifest(rig, **changes)

    claim = _claim(rig)

    assert (claim.status, claim.reason) == ('refused', reason)
    assert rig.manifest.exists() and not rig.spent.exists()


def test_an_unknown_field_or_a_duplicated_key_is_not_a_permit(rig):
    _manifest(rig, extra=True)
    assert _claim(rig).reason == 'manifest_fields'
    _write(rig.manifest, json.dumps(_manifest(rig)).replace(
        '"schema": 1', '"schema": 1, "schema": 1', 1).encode('utf-8'))
    assert _claim(rig).reason == 'manifest_invalid'
    assert rig.manifest.exists() and not rig.spent.exists()


def test_a_manifest_that_is_not_owner_only_is_consumed_untrusted(rig):
    _manifest(rig)
    rig.manifest.chmod(0o644)

    assert _claim(rig).reason == 'manifest_untrusted'
    assert not rig.manifest.exists() and rig.spent.exists()


def test_a_release_directory_that_is_not_private_refuses_before_touching_anything(rig):
    _manifest(rig)
    rig.release.chmod(0o755)

    assert _claim(rig).reason == 'release_root_untrusted'
    assert rig.manifest.exists() and not rig.spent.exists()


def test_a_symlinked_manifest_is_refused_unreadable(rig):
    elsewhere = rig.release / 'elsewhere.json'
    _write(elsewhere, _manifest(rig))
    rig.manifest.unlink()
    rig.manifest.symlink_to(elsewhere)

    assert _claim(rig).reason == 'manifest_unreadable'
    assert rig.manifest.is_symlink() and not rig.spent.exists()


def test_a_record_that_already_has_a_receipt_needs_no_permit(rig):
    _write(rig.record, _saved(wake_receipt={'barrier': 'wake_barrier_v1'}))
    _manifest(rig)

    assert _claim(rig).reason == 'record_not_legacy'
    assert not rig.manifest.exists() and rig.spent.exists()


def test_a_record_that_changed_after_provisioning_is_refused(rig):
    _manifest(rig)
    _write(rig.record, _saved(terminal_pid=100, sleep_pane_pid=100))

    assert _claim(rig).reason == 'record_changed'
    assert not rig.manifest.exists() and rig.spent.exists()


# --- the target must be stopped, unbound and idle ------------------------------------------------------


def test_a_target_that_is_not_stopped_and_unbound_is_refused(rig):
    _manifest(rig)
    rig.runtime.state = AgentState.BUSY
    assert _claim(rig).reason == 'runtime_not_stopped'
    _manifest(rig, nonce='b' * 32)
    rig.runtime.state = AgentState.STOPPED
    rig.runtime.pane_id = '%7'
    assert _claim(rig).reason == 'runtime_not_stopped'


def test_a_target_with_an_active_job_is_refused(rig):
    _manifest(rig)
    rig.dispatcher._state.active_job = lambda name: 'job-1'

    assert _claim(rig).reason == 'target_busy'
    assert not rig.manifest.exists() and rig.spent.exists()


def test_a_target_with_queued_or_pending_work_is_refused(rig):
    _manifest(rig)
    rig.dispatcher.queue = lambda target: {'agent': {'queue_depth': 0, 'pending_reply_count': 1}}

    assert _claim(rig).reason == 'target_busy'


def test_a_busy_gate_source_that_cannot_answer_refuses_strictly(rig):
    _manifest(rig)

    def broken(target):
        raise RuntimeError('queue unavailable')

    rig.dispatcher.queue = broken
    assert _claim(rig).reason == 'target_unknown'
    _manifest(rig, nonce='b' * 32)
    rig.dispatcher.queue = lambda target: {}
    assert _claim(rig).reason == 'target_unknown'


# --- the start handler ------------------------------------------------------------------------------


def _handler(rig, seen, *, fail=None):
    def start(**kwargs):
        seen['permit'] = lwp.current_permit()
        seen['names'] = kwargs['agent_names']
        seen['locks'] = (rig.lock.depth, rig.app.start_maintenance_lock.locked())
        if fail is not None:
            raise fail
        return NS(to_record=lambda: {'started': list(kwargs['agent_names'])})

    rig.app.runtime_supervisor = NS(start=start)
    rig.app.persist_start_policy = lambda **kwargs: None
    return start_handler.build_start_handler(rig.app)


def test_the_handler_claims_the_permit_under_both_locks_and_reports_it(rig):
    _manifest(rig)
    seen = {}

    response = _handler(rig, seen)({'agent_names': [AGENT], 'restore': True, 'auto_permission': True})

    assert seen['names'] == (AGENT,) and seen['permit']['nonce'] == NONCE
    assert seen['locks'] == (1, True)  # start maintenance lock first, then the chain lock
    assert response['legacy_wake_permit'] == GRANTED_REPORT and response['started'] == [AGENT]
    assert lwp.current_permit() is None and not rig.manifest.exists() and rig.spent.exists()


def test_the_handler_reports_a_refusal_and_still_runs_the_ordinary_start(rig):
    _manifest(rig, boot_id='0199aaaa-bbbb-4ccc-8ddd-eeeeffff0002')
    seen = {}

    response = _handler(rig, seen)({'agent_names': [AGENT]})

    assert seen['permit'] is None and seen['locks'] == (1, True)
    assert response['legacy_wake_permit'] == {'status': 'refused', 'agent': AGENT, 'reason': 'boot_changed',
                                              'nonce': NONCE}
    assert response['started'] == [AGENT] and not rig.manifest.exists()


def test_an_ordinary_start_never_reports_or_consumes_a_manifest(rig):
    _manifest(rig)
    seen = {}

    response = _handler(rig, seen)({'agent_names': []})

    assert seen['permit'] is None and 'legacy_wake_permit' not in response
    assert rig.manifest.exists() and not rig.spent.exists()


def test_the_handler_needs_no_dispatcher_when_no_manifest_exists(rig):
    del rig.app.dispatcher
    seen = {}

    response = _handler(rig, seen)({'agent_names': [AGENT]})

    assert seen['permit'] is None and 'legacy_wake_permit' not in response and response['started'] == [AGENT]


def test_the_handler_leaves_no_permit_behind_a_failed_start(rig):
    _manifest(rig)
    seen = {}

    with pytest.raises(RuntimeError):
        _handler(rig, seen, fail=RuntimeError('launch failed'))({'agent_names': [AGENT]})

    assert seen['permit']['nonce'] == NONCE and lwp.current_permit() is None
    assert rig.lock.depth == 0 and not rig.manifest.exists()


# --- the named start touches its own agent only -------------------------------------------------------


def test_the_named_start_launches_only_its_agent_and_spares_every_live_pane(tmp_path):
    socket = '/tmp/ccb-legacy-permit.sock'
    panes = {AGENT: '%5', OTHER: '%6'}
    launched, spared = [], {}

    def start(**kwargs):
        launched.append(kwargs['agent_name'])
        return NS(actions_taken=(), socket_name=None, runtime_pane_id=panes[kwargs['agent_name']],
                  project_socket_active_pane_id=panes[kwargs['agent_name']],
                  agent_result=CcbdStartupAgentResult(agent_name=kwargs['agent_name'], provider='codex',
                                                      action='launched', health='healthy', workspace_path='/ws',
                                                      timings_ms={}))

    def prepared(**kwargs):
        return tuple(NS(agent_name=name, spec=NS(provider='codex'), plan=NS(workspace_path='/ws'), binding=None,
                        raw_binding=None, stale_binding=False, window_name='main', provider_prepared=None,
                        provider_prepare_ms=0.0, binding_reject_reason=None) for name in kwargs['targets'])

    summary = run_start_flow(
        project_root=tmp_path, project_id=PROJECT, paths=NS(ccb_dir=tmp_path / '.ccb', ccbd_socket_path=socket),
        config=NS(agents={name: NS(provider='codex') for name in panes}, cmd_enabled=False),
        runtime_service=NS(_registry=NS(spec_for=lambda name: NS(provider='codex'))),
        requested_agents=(AGENT,), restore=True, auto_permission=True, cleanup_tmux_orphans=True,
        interactive_tmux_layout=False, tmux_socket_path=socket, tmux_session_name='ccb-' + PROJECT,
        tmux_workspace_window_name=None, namespace_epoch=1, workspace_window_id='@0', workspace_epoch=None,
        namespace_agent_panes=dict(panes), namespace_cmd_pane=None, namespace_pane_records=None,
        namespace_active_panes=tuple(panes.values()), namespace_topology_managed=True, namespace_backend_family=None,
        namespace_backend_impl='tmux', fresh_namespace=False, fresh_workspace=False, restart_agent_panes=None,
        clock=lambda: 'now', readiness_recorder=None,
        deps=replace(start_flow_deps(),
                     build_project_layout_plan_fn=lambda config, requested_agents=(), **kwargs: NS(
                         target_agent_names=tuple(requested_agents)),
                     prepare_start_agents_fn=prepared, start_agent_runtime_impl=start,
                     tmux_backend_cls=lambda **kwargs: NS(kill_pane=lambda pane_id: None),
                     inspect_project_namespace_pane_fn=lambda backend, pane_id, **kwargs: None,
                     cleanup_project_tmux_orphans_by_socket_fn=lambda **kwargs: spared.update(
                         kwargs['active_panes_by_socket']) or (),
                     tmux_cleanup_history_store_cls=lambda paths: NS(append=lambda event: None)),
    )

    assert launched == [AGENT]
    assert set(panes.values()) <= set(spared[socket])  # beta's running pane is not an orphan to this start
    assert [item.agent_name for item in summary.agent_results] == [AGENT] and summary.status == 'ok'


# --- schema 2: the receipt-advancement grant ---------------------------------------------------------

from ccbd.interrupted_wake_continuity import ABORTED_TURN_ROLES

TURN = '0199e0aa-1111-7222-8333-444455556777'
OTHER_TURN = '0199e0aa-1111-7222-8333-444455556888'
PRIOR_TURN = '0199e0aa-1111-7222-8333-444455556999'
RECEIPT_TOKEN = 'c' * 32
GONE, TICKS = 899999999, 7  # beyond every pid_max: provably exited


def _receipt(**changes):
    receipt = dict(barrier=wake_receipt.BARRIER, token=RECEIPT_TOKEN, boot_id=BOOT,
                   relay=[GONE, TICKS], child=None)
    return {**receipt, **changes}


def _line(obj):
    return json.dumps(obj).encode('utf-8') + b'\n'


def _message(timestamp, role):
    return _line(dict(timestamp=timestamp, type='response_item',
                      payload=dict(type='message', role=role, content=[])))


def _event(timestamp, kind, turn):
    return _line(dict(timestamp=timestamp, type='event_msg', payload=dict(type=kind, turn_id=turn)))


def _history_parts():
    """A sealed rollout: header, one prior settled turn, then the approved aborted turn."""
    header = _line(dict(timestamp='t0', type='session_meta', payload=dict(id=SESSION, cwd='/ws')))
    prior = [_event('t1', 'task_started', PRIOR_TURN), _message('t2', 'assistant'),
             _event('t3', 'turn_aborted', PRIOR_TURN)]
    turn = [_event('t4', 'task_started', TURN), _message('t5', ABORTED_TURN_ROLES[0]),
            _message('t6', ABORTED_TURN_ROLES[1]), _event('t7', 'token_count', TURN),
            _message('t8', ABORTED_TURN_ROLES[2]), _message('t9', ABORTED_TURN_ROLES[3]),
            _event('ta', 'turn_aborted', TURN)]
    return [header] + prior + turn


def _digest(parts):
    digest = hashlib.sha256()
    for line in parts:
        if json.loads(line).get('type') in ('response_item', 'compacted'):
            digest.update(line)
    return digest.hexdigest()


def _sealed_revisions():
    """The digest at the sealed boundary and over the whole approved rollout."""
    parts = _history_parts()
    boundary = next(index for index, line in enumerate(parts)
                    if json.loads(line).get('type') == 'event_msg'
                    and json.loads(line)['payload'].get('turn_id') == TURN)
    return _digest(parts[:boundary]), _digest(parts)


def _advance_custom(rig, lines, *, checkpoint_changes=None, saved_changes=None, **manifest_changes):
    """Provision a receipted waking record, its rollout and the schema 2 manifest that pins them."""
    rollout = rig.layout.ccb_dir / 'sessions' / f'{SESSION}.jsonl'
    rollout.parent.mkdir(parents=True, exist_ok=True)
    rollout.write_bytes(b''.join(lines))
    old, revision = _sealed_revisions()
    checkpoint = dict(session_id=SESSION, session_path=str(rollout), leaf_id=SESSION, revision=old)
    checkpoint.update(checkpoint_changes or {})
    saved = _saved(checkpoint=checkpoint, wake_receipt=_receipt(), terminal_pid=GONE, sleep_pane_pid=GONE,
                   ancestry=[[GONE - 1, TICKS]])
    saved.update(saved_changes or {})
    _write(rig.record, saved)
    sidecar = rig.layout.ccb_dir / session_filename_for_agent('codex', AGENT)
    data = dict(schema=2, candidate_build_id=BUILD, project_id=PROJECT, agent=AGENT, provider='codex',
                launch=LAUNCH, session_id=SESSION, record_sha256=hashlib.sha256(rig.record.read_bytes()).hexdigest(),
                old_generation=37, expected_generation=38, boot_id=BOOT, lower_ticks=222714313, upper_ticks=222714400,
                expiry_boottime=time.clock_gettime(time.CLOCK_BOOTTIME) + 3600, nonce=NONCE,
                history_sha256=hashlib.sha256(rollout.read_bytes()).hexdigest(),
                revision=revision, turn_id=TURN,
                sidecar_sha256=hashlib.sha256(sidecar.read_bytes()).hexdigest())
    data.update(manifest_changes)
    _write(rig.manifest, data)
    return rollout


def test_a_matching_schema2_start_spends_the_manifest_and_publishes_the_advancement_permit(rig):
    _advance_custom(rig, _history_parts())

    with lwp.migration_context(rig.app, (AGENT,)) as claim:
        assert (claim.status, claim.report) == ('granted', GRANTED_REPORT)
        assert set(claim.permit) == lwp.ADVANCE_FIELDS and claim.permit['schema'] == lwp.ADVANCE_SCHEMA
        assert claim.permit['turn_id'] == TURN
        assert rig.lock.depth == 1  # the dispatcher's own chain lock is held through the restore
        assert not rig.manifest.exists() and rig.spent.exists()
        assert lwp.current_permit() is claim.permit

    assert lwp.current_permit() is None


def test_a_schema2_permit_never_carries_a_record_without_a_receipt(rig):
    _advance_custom(rig, _history_parts())
    saved = json.loads(rig.record.read_bytes())
    saved.pop('wake_receipt')
    _write(rig.record, saved)
    data = json.loads(rig.manifest.read_bytes())
    data['record_sha256'] = hashlib.sha256(rig.record.read_bytes()).hexdigest()
    _write(rig.manifest, data)  # re-pin the manifest to the receipt-less record

    assert _claim(rig).reason == 'receipt_missing'
    assert not rig.manifest.exists() and rig.spent.exists()


@pytest.mark.parametrize('changes', [dict(token='zz'), dict(barrier='other'), dict(relay=None), dict(child=[1, 2])])
def test_a_schema2_record_with_an_invalid_receipt_is_refused_and_consumed(rig, changes):
    _advance_custom(rig, _history_parts(), saved_changes=dict(wake_receipt=_receipt(**changes)))

    assert _claim(rig).reason == 'wake_receipt_invalid'
    assert not rig.manifest.exists() and rig.spent.exists()


def test_a_schema2_record_whose_receipt_disagrees_with_the_record_is_refused(rig):
    _advance_custom(rig, _history_parts(), saved_changes=dict(terminal_pid=GONE + 2))
    assert _claim(rig).reason == 'receipt_conflict'
    child = wake_receipt.process_identity(os.getpid())
    _advance_custom(rig, _history_parts(), nonce='b' * 32,
                    saved_changes=dict(wake_receipt=_receipt(child=[child[0], child[1], child[0]])))
    assert _claim(rig).reason == 'wake_child_alive'


def test_a_schema2_record_whose_relay_is_still_alive_is_refused(rig):
    relay = wake_receipt.process_identity(os.getpid())[:2]
    _advance_custom(rig, _history_parts(), saved_changes=dict(wake_receipt=_receipt(relay=list(relay)),
                                                              terminal_pid=relay[0], sleep_pane_pid=relay[0]))

    assert _claim(rig).reason == 'relay_alive'
    assert not rig.manifest.exists() and rig.spent.exists()


def test_a_schema2_record_receipt_bound_to_another_boot_is_refused(rig):
    _advance_custom(rig, _history_parts(),
                    saved_changes=dict(wake_receipt=_receipt(boot_id='0199aaaa-bbbb-4ccc-8ddd-eeeeffff0002')))

    assert _claim(rig).reason == 'boot_changed'
    assert not rig.manifest.exists() and rig.spent.exists()


def test_a_schema2_record_that_changed_after_provisioning_is_refused(rig):
    rollout = _advance_custom(rig, _history_parts())
    saved = json.loads(rig.record.read_bytes())
    saved['terminal_pid'] = GONE + 1
    _write(rig.record, saved)

    assert _claim(rig).reason == 'record_changed'
    assert not rig.manifest.exists() and rig.spent.exists()


def test_a_schema2_sidecar_that_changed_after_provisioning_is_refused(rig):
    rollout = _advance_custom(rig, _history_parts())
    sidecar = rig.layout.ccb_dir / session_filename_for_agent('codex', AGENT)
    sidecar.write_bytes(sidecar.read_bytes() + b'\n')

    assert _claim(rig).reason == 'launch_changed'
    assert not rig.manifest.exists() and rig.spent.exists()


def test_a_schema2_history_that_changed_after_provisioning_is_refused(rig):
    rollout = _advance_custom(rig, _history_parts())
    rollout.write_bytes(rollout.read_bytes() + _line(dict(timestamp='t9', type='response_item',
                                                          payload=dict(type='message', role='user', content=[]))))

    assert _claim(rig).reason == 'history_changed'
    assert not rig.manifest.exists() and rig.spent.exists()


def test_a_schema2_revision_that_is_not_the_pinned_turn_digest_is_refused(rig):
    _advance_custom(rig, _history_parts(), revision='f' * 64)

    assert _claim(rig).reason == 'history_changed'
    assert not rig.manifest.exists() and rig.spent.exists()


def test_a_schema2_record_whose_checkpoint_is_not_the_approved_seal_is_refused(rig):
    _advance_custom(rig, _history_parts(), checkpoint_changes=dict(revision='short'))
    assert _claim(rig).reason == 'history_changed'
    assert not rig.manifest.exists() and rig.spent.exists()
    _advance_custom(rig, _history_parts(), nonce='b' * 32)
    saved = json.loads(rig.record.read_bytes())
    del saved['checkpoint']['revision']
    _write(rig.record, saved)
    data = json.loads(rig.manifest.read_bytes())
    data['record_sha256'] = hashlib.sha256(rig.record.read_bytes()).hexdigest()
    _write(rig.manifest, data)

    assert _claim(rig).reason == 'record_invalid'
    assert not rig.manifest.exists() and rig.spent.exists()


def test_a_schema2_history_tolerates_metadata_changes_before_the_seal(rig):
    parts = _history_parts()
    parts[0] = _line({**json.loads(parts[0]), 'timestamp': 'tX'})
    _advance_custom(rig, parts)

    with lwp.migration_context(rig.app, (AGENT,)) as claim:
        assert claim.status == 'granted'
        assert lwp.current_permit() is claim.permit

    assert lwp.current_permit() is None and rig.spent.exists()


def _foreign(line):
    item = json.loads(line)
    item['payload']['turn_id'] = OTHER_TURN
    return _line(item)


@pytest.mark.parametrize('case, mutate, changes, reason', [
    ('a trailing item', lambda parts: parts + [_message('td', 'user')], {}, 'history_changed'),
    ('swapped message roles', lambda parts: parts[:5] + [parts[6], parts[5]] + parts[7:], {}, 'history_changed'),
    ('a foreign start', lambda parts: parts[:4] + [_foreign(parts[4])] + parts[5:], {}, 'history_changed'),
    ('a foreign abort', lambda parts: parts[:10] + [_foreign(parts[10])], {}, 'history_changed'),
    ('a missing abort', lambda parts: parts[:10], {}, 'history_changed'),
    ('a second start', lambda parts: parts[:8] + [_event('tb', 'task_started', OTHER_TURN)] + parts[8:],
     {}, 'history_changed'),
    ('an unapproved suffix', lambda parts: parts[:4], {}, 'history_changed'),
    ('a prepended item', lambda parts: [_message('t-1', 'assistant')] + parts, {}, 'history_changed'),
    ('an unparsable line', lambda parts: [b'{"type": \n'] + parts, {}, 'history_changed'),
    ('a torn tail', lambda parts: parts[:-1] + [parts[-1][:-1]], {}, 'not_durable'),
])
def test_a_schema2_history_that_is_not_the_pinned_suffix_is_refused(rig, case, mutate, changes, reason):
    _advance_custom(rig, mutate(list(_history_parts())), **changes)

    assert (case, _claim(rig).reason) == (case, reason)
    assert not rig.manifest.exists() and rig.spent.exists()


@pytest.mark.parametrize('turn_id', [TURN.upper(), TURN.replace('-', ''), 'not-a-uuid'])
def test_a_schema2_turn_id_must_be_a_canonical_uuid(rig, turn_id):
    _advance_custom(rig, _history_parts(), turn_id=turn_id)

    assert _claim(rig).reason == 'manifest_invalid'
    assert rig.manifest.exists() and not rig.spent.exists()


def test_a_schema2_manifest_must_carry_exactly_the_advancement_fields(rig):
    rollout = _advance_custom(rig, _history_parts())
    data = json.loads(rig.manifest.read_bytes())
    del data['revision']
    _write(rig.manifest, data)
    assert _claim(rig).reason == 'manifest_fields'
    data['revision'] = 1
    _write(rig.manifest, data)
    assert _claim(rig).reason == 'manifest_invalid'
    _manifest(rig, schema=2)  # the legacy field set is never a schema 2 permit
    assert _claim(rig).reason == 'manifest_schema'
    assert rig.manifest.exists() and not rig.spent.exists()


def test_a_schema2_nonce_is_never_granted_twice(rig):
    _advance_custom(rig, _history_parts())
    with lwp.migration_context(rig.app, (AGENT,)) as first:
        assert first.status == 'granted'
    _advance_custom(rig, _history_parts())

    claim = _claim(rig)

    assert (claim.status, claim.reason) == ('refused', 'permit_replayed')
    assert rig.manifest.exists() and rig.spent.exists()


# --- schema 3: the interrupted Pi wake grant -------------------------------------------------------

PI_SESSION = '01990000-1111-7222-8333-444455556777'
PI_RELAY, PI_CHILD = GONE, GONE - 2
# sha256 over pi's history domain and the session id: the canonical revision of a message-free journal.
_PI_EMPTY_REVISION = hashlib.sha256(b'ccb pi history 1\n' + PI_SESSION.encode('ascii') + b'\n').hexdigest()


def _pi_journal():
    """The gen42 journal shape: a message-free header, then the one appended change pair."""
    header = _line(dict(type='session', id=PI_SESSION, cwd='/ws', home='/home'))
    pair = (_line(dict(id='pi-mc', parentId=None, type='custom', customType='model_change')),
            _line(dict(id='pi-tlc', parentId='pi-mc', type='custom', customType='thinking_level_change')))
    return header + b''.join(pair)


def _pi_saved(**extra):
    saved = _saved(binding=dict(project_id=PROJECT, agent=AGENT, provider='pi', pane='%2', socket='/tmp/x.sock',
                                launch=LAUNCH, cwd='/ws', signature='sig'),
                   checkpoint=dict(session_id=PI_SESSION, session_path='/ws/.pi/session/main.jsonl',
                                   revision=_PI_EMPTY_REVISION, leaf_id=''),
                   terminal_pid=PI_RELAY, sleep_pane_pid=PI_RELAY)
    saved.update(extra)
    return saved


def _pi_custom(rig, *, journal=None, saved_changes=None, **manifest_changes):
    """Provision a receipt-less Pi waking record, its rollout, its ``.pi-session`` sidecar and the manifest."""
    journal = _pi_journal() if journal is None else journal
    rollout = rig.layout.ccb_dir / 'sessions' / f'{PI_SESSION}.jsonl'
    rollout.parent.mkdir(parents=True, exist_ok=True)
    rollout.write_bytes(journal)
    _write(rig.record, _pi_saved(**(saved_changes or {})))
    sidecar = rig.layout.ccb_dir / session_filename_for_agent('pi', AGENT)
    _write(sidecar, dict(agent_name=AGENT, ccb_session_id=LAUNCH, pi_session_id=PI_SESSION))
    rig.runtime.provider = 'pi'
    rig.app.registry.spec_for = lambda name: NS(provider='pi')
    header = journal.partition(b'\n')[0] + b'\n'
    data = dict(schema=3, candidate_build_id=BUILD, project_id=PROJECT, agent=AGENT, provider='pi',
                launch=LAUNCH, session_id=PI_SESSION,
                record_sha256=hashlib.sha256(rig.record.read_bytes()).hexdigest(),
                sidecar_sha256=hashlib.sha256(sidecar.read_bytes()).hexdigest(),
                old_generation=37, expected_generation=38, boot_id=BOOT,
                lower_ticks=222714313, upper_ticks=222714400,
                expiry_boottime=time.clock_gettime(time.CLOCK_BOOTTIME) + 3600, nonce=NONCE,
                prefix_bytes=len(header), prefix_sha256=hashlib.sha256(header).hexdigest(),
                history_sha256=hashlib.sha256(journal).hexdigest(),
                revision=_PI_EMPTY_REVISION, leaf_id='',
                relay_pid=PI_RELAY, relay_ticks=TICKS, child_pid=PI_CHILD, child_ticks=TICKS,
                child_pgid=PI_CHILD, child_sid=PI_CHILD)
    data.update(manifest_changes)
    _write(rig.manifest, data)
    return rollout


def test_a_matching_schema3_start_spends_the_manifest_and_publishes_the_pi_permit(rig):
    _pi_custom(rig)
    data = json.loads(rig.manifest.read_bytes())

    with lwp.migration_context(rig.app, (AGENT,)) as claim:
        assert (claim.status, claim.report) == ('granted', GRANTED_REPORT)
        assert lwp.current_permit() is claim.permit
        assert claim.permit == data and set(claim.permit) == lwp.PI_FIELDS  # exact fields, typed as provisioned
        assert claim.permit['child_pgid'] == claim.permit['child_sid'] == claim.permit['child_pid']
        assert rig.lock.depth == 1  # the dispatcher's own chain lock is held through the restore
        assert not rig.manifest.exists() and rig.spent.exists()

    assert lwp.current_permit() is None


def test_a_schema3_permit_never_carries_a_receipted_record(rig):
    _pi_custom(rig)
    saved = json.loads(rig.record.read_bytes())
    saved['wake_receipt'] = _receipt()
    _write(rig.record, saved)
    data = json.loads(rig.manifest.read_bytes())
    data['record_sha256'] = hashlib.sha256(rig.record.read_bytes()).hexdigest()
    _write(rig.manifest, data)  # re-pin the manifest to the receipted record

    assert _claim(rig).reason == 'record_not_legacy'
    assert not rig.manifest.exists() and rig.spent.exists()


def test_a_schema3_record_bound_to_another_provider_is_refused(rig):
    _pi_custom(rig)
    saved = json.loads(rig.record.read_bytes())
    saved['binding']['provider'] = 'codex'
    _write(rig.record, saved)
    data = json.loads(rig.manifest.read_bytes())
    data['record_sha256'] = hashlib.sha256(rig.record.read_bytes()).hexdigest()
    _write(rig.manifest, data)

    assert _claim(rig).reason == 'record_scope_mismatch'
    assert not rig.manifest.exists() and rig.spent.exists()


def test_a_schema3_sidecar_without_the_pinned_session_is_refused(rig):
    _pi_custom(rig)
    sidecar = rig.layout.ccb_dir / session_filename_for_agent('pi', AGENT)
    _write(sidecar, dict(agent_name=AGENT, ccb_session_id=LAUNCH, pi_session_id='other-session'))
    data = json.loads(rig.manifest.read_bytes())
    data['sidecar_sha256'] = hashlib.sha256(sidecar.read_bytes()).hexdigest()  # re-pin the moved sidecar
    _write(rig.manifest, data)

    assert _claim(rig).reason == 'launch_mismatch'
    assert not rig.manifest.exists() and rig.spent.exists()


def test_a_schema3_sidecar_that_changed_after_provisioning_is_refused(rig):
    _pi_custom(rig)
    sidecar = rig.layout.ccb_dir / session_filename_for_agent('pi', AGENT)
    sidecar.write_bytes(sidecar.read_bytes() + b'\n')

    assert _claim(rig).reason == 'launch_changed'
    assert not rig.manifest.exists() and rig.spent.exists()


def test_a_schema3_record_that_changed_after_provisioning_is_refused(rig):
    _pi_custom(rig)
    _write(rig.record, _pi_saved(terminal_pid=PI_RELAY + 1, sleep_pane_pid=PI_RELAY + 1))

    assert _claim(rig).reason == 'record_changed'
    assert not rig.manifest.exists() and rig.spent.exists()


def test_a_schema3_manifest_for_a_codex_target_is_refused(rig):
    _pi_custom(rig)
    rig.runtime.provider = 'codex'
    rig.app.registry.spec_for = lambda name: NS(provider='codex')

    assert _claim(rig).reason == 'provider_mismatch'
    assert not rig.manifest.exists() and rig.spent.exists()


def test_a_schema3_relay_must_be_the_records_terminal(rig):
    _pi_custom(rig, relay_pid=PI_RELAY + 1)
    assert _claim(rig).reason == 'cohort_mismatch'
    _pi_custom(rig, nonce='b' * 32, saved_changes=dict(sleep_pane_pid=PI_RELAY + 1))
    assert _claim(rig).reason == 'cohort_mismatch'
    assert not rig.manifest.exists() and rig.spent.exists()


def test_a_schema3_permit_still_passes_the_lease_gates_first(rig):
    _pi_custom(rig, expiry_boottime=1.0)

    assert _claim(rig).reason == 'permit_expired'
    assert not rig.manifest.exists() and rig.spent.exists()


@pytest.mark.parametrize('changes', [
    dict(prefix_bytes=0),
    dict(relay_pid=True),
    dict(child_ticks='7'),
    dict(prefix_sha256='f' * 63),
    dict(leaf_id=None),
])
def test_a_malformed_pi_manifest_is_refused_and_never_touched(rig, changes):
    _pi_custom(rig, **changes)

    claim = _claim(rig)

    assert (claim.status, claim.reason) == ('refused', 'manifest_invalid')
    assert rig.manifest.exists() and not rig.spent.exists()


@pytest.mark.parametrize('changes', [
    dict(child_pgid=PI_CHILD + 1),
    dict(child_sid=PI_CHILD + 1),
    dict(relay_pid=PI_CHILD),
])
def test_a_pi_cohort_that_is_not_a_self_grouped_child_is_refused(rig, changes):
    _pi_custom(rig, **changes)

    claim = _claim(rig)

    assert (claim.status, claim.reason) == ('refused', 'cohort_invalid')
    assert rig.manifest.exists() and not rig.spent.exists()


@pytest.mark.parametrize('session_id', [PI_SESSION.replace('-', ''), 'pi-main-session', '{' + PI_SESSION + '}'])
def test_a_schema3_session_id_must_be_canonical(rig, session_id):
    _pi_custom(rig, session_id=session_id)

    assert _claim(rig).reason == 'manifest_invalid'
    assert rig.manifest.exists() and not rig.spent.exists()


def test_a_schema3_expiry_must_be_finite(rig):
    _pi_custom(rig)
    raw = rig.manifest.read_bytes()
    expiry = json.dumps(json.loads(raw)['expiry_boottime']).encode()
    rig.manifest.write_bytes(raw.replace(expiry, b'1e400', 1))

    assert _claim(rig).reason == 'manifest_invalid'
    assert rig.manifest.exists() and not rig.spent.exists()


def test_a_schema3_manifest_must_carry_exactly_the_pi_fields(rig):
    _pi_custom(rig)
    data = json.loads(rig.manifest.read_bytes())
    del data['leaf_id']
    _write(rig.manifest, data)
    assert _claim(rig).reason == 'manifest_fields'
    core = {key: value for key, value in data.items() if key in lwp.FIELDS}
    _write(rig.manifest, json.dumps({**core, 'schema': 3, 'history_sha256': 'a' * 64, 'revision': 'b' * 64,
                                     'turn_id': TURN, 'sidecar_sha256': 'c' * 64}).encode('utf-8'))
    assert _claim(rig).reason == 'manifest_schema'  # exactly the schema 2 field set is never a schema 3 permit
    _pi_custom(rig, schema=2)  # the pi field set is never a schema 2 permit
    assert _claim(rig).reason == 'manifest_schema'
    _manifest(rig, schema=3)  # the legacy field set is never a schema 3 permit
    assert _claim(rig).reason == 'manifest_schema'
    assert rig.manifest.exists() and not rig.spent.exists()


def test_a_schema3_manifest_is_left_for_the_start_it_names(rig):
    _pi_custom(rig)

    claim = _claim(rig, (OTHER,))

    assert (claim.status, claim.report) == ('absent', None)
    assert rig.manifest.exists() and not rig.spent.exists()


def test_a_schema3_nonce_is_never_granted_twice(rig):
    _pi_custom(rig)
    with lwp.migration_context(rig.app, (AGENT,)) as first:
        assert first.status == 'granted'
    _pi_custom(rig)

    claim = _claim(rig)

    assert (claim.status, claim.reason) == ('refused', 'permit_replayed')
    assert rig.manifest.exists() and rig.spent.exists()


def test_the_schema3_claim_never_opens_the_pinned_journal(rig):
    rollout = _pi_custom(rig)
    rollout.unlink()

    with lwp.migration_context(rig.app, (AGENT,)) as claim:
        assert (claim.status, claim.report) == ('granted', GRANTED_REPORT)
        assert lwp.current_permit() is claim.permit

    assert lwp.current_permit() is None and rig.spent.exists()
