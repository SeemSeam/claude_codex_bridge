"""A schema-2 permit advances an interrupted Codex wake to the one aborted turn the wake appended."""
from __future__ import annotations

from contextlib import contextmanager
import errno
import hashlib
import json
from types import SimpleNamespace

import pytest

from agents.models import AgentState
from ccbd import interactive_hibernation_restart as restart
from ccbd import interrupted_wake_continuity as continuity
from ccbd import legacy_codex_owner, legacy_wake_permit
from provider_backends.codex import interactive_residency
from provider_backends.residency import wake_receipt
from provider_backends.residency.native_pane import NativeConflict
from storage.atomic import atomic_write_json
from terminal_runtime.retained_frame import read_record

SESSION = '0199abcd-1111-4ccc-8ddd-444455556666'
PRIOR, TURN, OTHER = ('01990000-1111-7222-8333-44445555' + tail for tail in ('aaaa', 'bbbb', 'cccc'))
BOOT = '0199aaaa-bbbb-4ccc-8ddd-eeeeffff0001'
RECEIPT = dict(barrier='wake_barrier_v1', token='a' * 32, boot_id=BOOT, relay=[99, 5], child=[100, 6, 100])
DIGEST_LINES = ('response_item', 'compacted')


def _line(item):
    return (json.dumps(item) + '\n').encode('utf-8')


def _item(kind, payload):
    return {'type': kind, 'payload': payload}


def _event(name, **fields):
    return _item('event_msg', {'type': name, **fields})


def _message(role):
    return _item('response_item', {'type': 'message', 'role': role, 'content': []})


def _prefix(cwd):
    """The settled history the old checkpoint sealed: its prior turn complete, nothing pending."""
    return [_item('session_meta', {'id': SESSION, 'cwd': str(cwd)}), _event('task_started', turn_id=PRIOR),
            _message('user'), _message('assistant'), _item('token_usage_record', {}), _event('token_count'),
            _event('task_complete', turn_id=PRIOR), _event('thread_settings_applied')]


def _suffix():
    """Exactly what the interrupted wake appended, after the old history's complete metadata; the
    concatenation keeps the observed line order."""
    return [_event('task_started', turn_id=TURN, turn_trigger={'kind': 'resume'}), _message('developer'),
            _message('user'), _item('world_state', {}), _item('turn_context', {}), _message('user'),
            _event('item_completed', turn_id=TURN), _message('developer'), _event('turn_aborted', turn_id=TURN)]


def _revision(items):
    """The checkpoint digest ``_inspect_rollout`` computes: every ``response_item``/``compacted`` line."""
    return hashlib.sha256(b''.join(_line(item) for item in items if item['type'] in DIGEST_LINES)).hexdigest()


@pytest.fixture
def rig(tmp_path, monkeypatch):
    """A receipt waking record whose rollout gained exactly the observed aborted turn after its seal."""
    cwd = tmp_path.resolve()
    sessions = cwd / 'home' / 'sessions'
    rollout = sessions / '2026' / '01' / '01' / f'rollout-2026-01-01T00-00-00-{SESSION}.jsonl'
    rollout.parent.mkdir(parents=True)
    prefix = _prefix(cwd)
    rollout.write_bytes(b''.join(map(_line, prefix)))
    sealed, active = interactive_residency._inspect_rollout(sessions, cwd, SESSION, str(rollout))
    assert not active
    rollout.write_bytes(b''.join(map(_line, prefix + _suffix())))
    path, sidecar = cwd / 'interactive-hibernation.json', cwd / 'sidecar.json'
    socket, name, launch, pane = str(cwd / 'tmux.sock'), 'alpha', 'old-launch', '%2'
    runtime = SimpleNamespace(project_id='project', agent_name=name, provider='codex', workspace_path=str(cwd),
                              state=AgentState.STOPPED, desired_state='stopped')
    spec = SimpleNamespace(provider='codex')
    registry = SimpleNamespace(get=lambda _: runtime, spec_for=lambda _: spec)
    layout = SimpleNamespace(project_id='project', project_root=cwd, agent_dir=lambda _: cwd)
    source = SimpleNamespace(_layout=layout, _registry=registry)
    calls, proven = [], []

    class Binding:
        uses_pane_terminal = True
        app_server = False

        def __init__(self, rt, own_launch):
            self.runtime, self.launch = rt, own_launch
            self.cwd, self.sessions_root, self.editor = cwd, sessions, cwd / 'editor.sock'

        def restart_command(self, saved):
            calls.append(('resume', saved['revision']))
            return 'exact resume'

        def replace_placeholder(self, record):
            committed = read_record(record)  # what the first write of the publication left
            calls.append(('committed', committed['phase'], committed['checkpoint']['revision'],
                          'wake_receipt' in committed, 'replacement_binding' in committed))

        def wait_for_frame(self, _record):
            calls.append('frame')
            return 123

    @contextmanager
    def writers(home, sid):
        calls.append(('locked', home, sid))
        try:
            yield
        finally:
            calls.append('released')

    monkeypatch.setattr(restart.policy, 'signature', lambda _: 'signature')
    monkeypatch.setattr(restart, '_sidecar_path', lambda *_: sidecar)
    monkeypatch.setattr(restart, 'binding_for', lambda rt, data, _: Binding(rt, data))
    monkeypatch.setattr(restart, 'exited', lambda _: True)
    monkeypatch.setattr(restart, 'build_provider_runtime_backend_ref', lambda **_: {})
    monkeypatch.setattr(restart, '_attached', lambda *_, **kw: kw['launched'])
    monkeypatch.setattr(wake_receipt, 'verify_abandoned_wake',
                        lambda saved: proven.append(saved['checkpoint']['revision']))
    monkeypatch.setattr(legacy_codex_owner, '_writers', writers)
    monkeypatch.setattr(legacy_wake_permit, 'current_permit', lambda: None)
    atomic_write_json(sidecar, dict(ccb_session_id=launch, pane_id=pane, tmux_socket_path=socket,
                                    codex_resume_id=SESSION, codex_session_id=SESSION,
                                    codex_session_path=str(rollout)))
    saved = dict(phase='waking',
                 binding=dict(project_id='project', agent=name, provider='codex', pane=pane, socket=socket,
                              launch=launch, cwd=str(cwd), signature='signature'),
                 checkpoint=sealed, frame=dict(cols=10, rows=1, screen='original\n', exit_format=None),
                 ancestry=[[100, 200]], terminal_pid=99, sleep_pane_pid=99, wake_receipt=dict(RECEIPT))
    atomic_write_json(path, saved)
    permit = dict(schema=2, project_id='project', provider='codex', agent=name, launch=launch, session_id=SESSION,
                  boot_id=BOOT, lower_ticks=1, upper_ticks=2, turn_id=TURN,
                  record_sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
                  sidecar_sha256=hashlib.sha256(sidecar.read_bytes()).hexdigest(),
                  history_sha256=hashlib.sha256(rollout.read_bytes()).hexdigest(),
                  revision=interactive_residency.checkpoint(sessions, cwd, SESSION, str(rollout))['revision'])
    return SimpleNamespace(path=path, sidecar=sidecar, rollout=rollout, sessions=sessions, cwd=cwd, socket=socket,
                           pane=pane, name=name, launch=launch, source=source, saved=saved, sealed=sealed,
                           permit=permit, prefix=prefix, calls=calls, proven=proven, Binding=Binding)


def _repin(rig, items):
    """Rewrite the rollout to ``items`` and pin the permit to it, so that only its shape can refuse."""
    rig.rollout.write_bytes(b''.join(map(_line, items)))
    return {**rig.permit, 'history_sha256': hashlib.sha256(rig.rollout.read_bytes()).hexdigest(),
            'revision': _revision(items)}


def _restore(rig, listing, *, proves=True):
    return restart.restore_sleep(
        rig.source, rig.name, socket=rig.socket, pane=rig.pane, namespace_ref={},
        proves_pane=lambda socket, pane, launch='': proves and (socket, pane, launch) == (rig.socket, rig.pane, ''),
        list_panes=lambda _: listing,
    )


def _refused(rig, monkeypatch, permit, *, listing=None, proves=True):
    """Restore under ``permit`` and return the typed refusal; the record and sidecar must be as before."""
    monkeypatch.setattr(legacy_wake_permit, 'current_permit', lambda: permit)
    before = rig.path.read_bytes(), rig.sidecar.read_bytes()
    with pytest.raises(restart.WakeUnproven, match=restart.WAKE_UNPROVEN) as refused:
        _restore(rig, {rig.pane: ('0', rig.name, '')} if listing is None else listing, proves=proves)
    assert (rig.path.read_bytes(), rig.sidecar.read_bytes()) == before
    assert not any(isinstance(call, tuple) and call[0] == 'committed' for call in rig.calls)
    return refused.value.detail


# --- the scan --------------------------------------------------------------------------------------


def test_scan_accepts_exactly_the_observed_continuation(rig):
    advanced = continuity.advanced_checkpoint(rig.rollout.read_bytes(), rig.sealed, rig.permit)

    assert advanced == {**rig.sealed, 'revision': rig.permit['revision']} != rig.sealed
    assert interactive_residency._inspect_rollout(rig.sessions, rig.cwd, SESSION, str(rig.rollout)) == (advanced, False)


def test_a_repin_of_the_untouched_continuation_still_passes(rig):
    permit = _repin(rig, [*rig.prefix, *_suffix()])

    assert continuity.advanced_checkpoint(rig.rollout.read_bytes(), rig.sealed, permit) == {
        **rig.sealed, 'revision': rig.permit['revision']}


def _mutated(case):
    """``(prefix, suffix)``: the observed continuation with the one thing an approved one never has."""
    changes = {
        'extra_item_in_turn': lambda p, s: (p, s[:8] + [_message('developer')] + s[8:]),
        'item_after_abort': lambda p, s: (p, s + [_message('user')]),
        'open_turn': lambda p, s: (p, s[:-1]),
        'completed_turn': lambda p, s: (p, s[:-1] + [_event('task_complete', turn_id=TURN)]),
        'second_turn': lambda p, s: (p, s + [_event('task_started', turn_id=OTHER), _event('turn_aborted', turn_id=OTHER)]),
        'turn_started_twice': lambda p, s: (p, s[:3] + [_event('task_started', turn_id=TURN)] + s[3:]),
        'compaction': lambda p, s: (p, s[:3] + [_item('compacted', {})] + s[3:]),
        'model_output': lambda p, s: (p, s[:2] + [_message('assistant')] + s[3:]),
        'item_before_turn': lambda p, s: (p, [_message('user')] + s),
        'unknown_prior_close': lambda p, s: (p[:6] + [_event('task_complete', turn_id=OTHER)] + p[7:], s),
        'unattributed_abort': lambda p, s: (p, s[:-1] + [_event('turn_aborted')]),
        'duplicate_abort': lambda p, s: (p, s + [_event('turn_aborted', turn_id=TURN)]),
        'second_session_header': lambda p, s: (p, [_item('session_meta', {'id': SESSION, 'cwd': 'elsewhere'})] + s),
        'substituted_prefix': lambda p, s: (p[:3] + [_message('user')] + p[4:], s),
    }
    return changes[case](_prefix('anywhere'), _suffix())


@pytest.mark.parametrize('case', ['extra_item_in_turn', 'item_after_abort', 'open_turn', 'completed_turn', 'second_turn',
                                  'turn_started_twice', 'compaction', 'model_output', 'item_before_turn',
                                  'unknown_prior_close', 'unattributed_abort', 'duplicate_abort',
                                  'second_session_header', 'substituted_prefix'])
def test_scan_refuses_every_other_shape_even_when_the_permit_pins_it(rig, case):
    prefix, suffix = _mutated(case)
    permit = _repin(rig, [*prefix, *suffix])

    with pytest.raises(NativeConflict, match='history_changed'):
        continuity.advanced_checkpoint(rig.rollout.read_bytes(), rig.sealed, permit)


def test_scan_refuses_an_incomplete_last_line(rig):
    rig.rollout.write_bytes(rig.rollout.read_bytes()[:-1])

    with pytest.raises(NativeConflict, match='not_durable'):
        continuity.advanced_checkpoint(rig.rollout.read_bytes(), rig.sealed, {
            **rig.permit, 'history_sha256': hashlib.sha256(rig.rollout.read_bytes()).hexdigest()})


@pytest.mark.parametrize('field, value', [('history_sha256', '0' * 64), ('revision', '0' * 64), ('turn_id', PRIOR),
                                          ('turn_id', TURN.upper()), ('turn_id', None)])
def test_scan_refuses_a_permit_that_pins_something_else(rig, field, value):
    with pytest.raises(NativeConflict, match='history_changed'):
        continuity.advanced_checkpoint(rig.rollout.read_bytes(), rig.sealed, {**rig.permit, field: value})


# --- the writer exclusion --------------------------------------------------------------------------


def test_exclusion_holds_the_session_writer_locks_in_the_codex_home(rig):
    with continuity.exclusion(rig.saved, rig.sessions, rig.permit):
        assert rig.calls == [('locked', rig.sessions.parent, SESSION)]
    assert rig.calls == [('locked', rig.sessions.parent, SESSION), 'released']


@pytest.mark.parametrize('change, reason', [('elsewhere', 'continuity_session_unknown'),
                                            ('uppercase_session', 'continuity_session_unknown'),
                                            ('missing_lock', 'continuity_owner_unknown'),
                                            ('busy_writer', 'continuity_writer_busy')])
def test_exclusion_refuses_what_it_cannot_lock(rig, monkeypatch, change, reason):
    saved, permit = rig.saved, rig.permit
    if change == 'elsewhere':
        (rig.cwd / 'elsewhere.jsonl').write_bytes(b'')
        saved = {**saved, 'checkpoint': {**rig.sealed, 'session_path': str(rig.cwd / 'elsewhere.jsonl')}}
    elif change == 'uppercase_session':
        permit = {**permit, 'session_id': SESSION.upper()}
    else:
        errno_code = errno.ENOENT if change == 'missing_lock' else errno.EAGAIN

        @contextmanager
        def refused(*_):
            raise OSError(errno_code, 'unavailable')
            yield

        monkeypatch.setattr(legacy_codex_owner, '_writers', refused)
    with pytest.raises(NativeConflict, match=reason):
        with continuity.exclusion(saved, rig.sessions, permit):
            pass
    assert rig.calls == []


# --- the restore transaction -----------------------------------------------------------------------


def test_a_matching_permit_advances_the_checkpoint_and_commits_it_with_the_replacement_binding(rig, monkeypatch):
    advanced = {**rig.sealed, 'revision': rig.permit['revision']}
    monkeypatch.setattr(legacy_wake_permit, 'current_permit', lambda: rig.permit)

    assert _restore(rig, {rig.pane: ('0', rig.name, '')})

    sealed = read_record(rig.path)
    assert sealed['phase'] == 'hibernated' and sealed['checkpoint'] == advanced
    assert 'wake_receipt' not in sealed and 'replacement_binding' not in sealed
    assert sealed['frame'] == rig.saved['frame'] and sealed['binding'] == rig.saved['binding']
    assert sealed['terminal_pid'] == sealed['sleep_pane_pid'] == 123
    assert read_record(rig.sidecar)['codex_resume_id'] == SESSION == read_record(rig.sidecar)['codex_session_id']
    assert rig.proven == [rig.sealed['revision']]  # the abandoned-wake proof still ran, under the locks
    assert rig.calls == [('locked', rig.sessions.parent, SESSION), ('resume', advanced['revision']),
                         ('committed', 'hibernated', advanced['revision'], False, True), 'frame', 'released']


def test_an_ordinary_start_fences_the_moved_history_and_leaves_the_record_for_a_named_restore(rig, monkeypatch):
    assert _refused(rig, monkeypatch, None) == 'history_changed'
    assert rig.proven == [rig.sealed['revision']] and rig.calls == []


def test_a_prior_turn_the_old_history_left_open_is_unsettled_even_when_pinned(rig, monkeypatch):
    unsettled = [item for item in rig.prefix if item != _event('task_complete', turn_id=PRIOR)]
    permit = _repin(rig, [*unsettled, *_suffix()])

    assert _refused(rig, monkeypatch, permit) == 'provider_turn_unsettled'
    assert rig.calls == [('locked', rig.sessions.parent, SESSION), 'released']


def test_schema2_never_stands_in_for_a_missing_receipt(rig, monkeypatch):
    atomic_write_json(rig.path, {key: value for key, value in rig.saved.items() if key != 'wake_receipt'})
    permit = {**rig.permit, 'record_sha256': hashlib.sha256(rig.path.read_bytes()).hexdigest()}

    assert _refused(rig, monkeypatch, permit) == 'wake_receipt_missing'
    assert rig.proven == [] and rig.calls == []


@pytest.mark.parametrize('field, value', [('sidecar_sha256', '0' * 64), ('record_sha256', '0' * 64),
                                          ('launch', 'other-launch'), ('session_id', PRIOR)])
def test_a_permit_that_does_not_pin_this_record_and_launch_refuses_before_any_proof(rig, monkeypatch, field, value):
    assert _refused(rig, monkeypatch, {**rig.permit, field: value}) == 'continuity_scope_mismatch'
    assert rig.proven == [] and rig.calls == []


def test_a_sidecar_rewritten_since_provisioning_is_not_the_approved_launch(rig, monkeypatch):
    atomic_write_json(rig.sidecar, {**read_record(rig.sidecar), 'codex_native_invocation': 'codex resume other'})

    assert _refused(rig, monkeypatch, rig.permit) == 'continuity_scope_mismatch'
    assert rig.proven == [] and rig.calls == []


def test_the_abandoned_wake_proof_is_still_required_under_a_permit(rig, monkeypatch):
    def alive(saved):
        raise NativeConflict('wake_child_alive')

    monkeypatch.setattr(wake_receipt, 'verify_abandoned_wake', alive)

    assert _refused(rig, monkeypatch, rig.permit) == 'wake_child_alive'
    assert rig.calls == [('locked', rig.sessions.parent, SESSION), 'released']


def test_a_busy_codex_writer_refuses_before_any_proof(rig, monkeypatch):
    @contextmanager
    def busy(*_):
        raise OSError(errno.EAGAIN, 'busy')
        yield

    monkeypatch.setattr(legacy_codex_owner, '_writers', busy)

    assert _refused(rig, monkeypatch, rig.permit) == 'continuity_writer_busy'
    assert rig.proven == [] and rig.calls == []


def test_a_rollout_that_moves_during_the_proof_is_refused_and_nothing_is_published(rig, monkeypatch):
    inspect = interactive_residency._inspect_rollout

    def moving(*args):
        with rig.rollout.open('ab') as log:
            log.write(_line(_event('token_count')))
        return inspect(*args)

    monkeypatch.setattr(interactive_residency, '_inspect_rollout', moving)

    assert _refused(rig, monkeypatch, rig.permit) == 'history_changed'
    assert 'frame' not in rig.calls


def test_a_record_replaced_during_the_proof_is_not_committed(rig, monkeypatch):
    def replaced(saved):
        atomic_write_json(rig.path, {**saved, 'terminal_pid': 100, 'sleep_pane_pid': 100})

    monkeypatch.setattr(wake_receipt, 'verify_abandoned_wake', replaced)
    monkeypatch.setattr(legacy_wake_permit, 'current_permit', lambda: rig.permit)
    with pytest.raises(restart.WakeUnproven, match=restart.WAKE_UNPROVEN) as refused:
        _restore(rig, {rig.pane: ('0', rig.name, '')})
    assert refused.value.detail == 'continuity_scope_mismatch'
    sealed = read_record(rig.path)
    assert sealed['phase'] == 'waking' and sealed['checkpoint'] == rig.sealed and 'wake_receipt' in sealed
    assert not any(isinstance(call, tuple) and call[0] == 'committed' for call in rig.calls)


def test_a_failure_before_the_first_write_leaves_the_old_authority_fenced(rig, monkeypatch):
    before = rig.path.read_bytes()
    monkeypatch.setattr(legacy_wake_permit, 'current_permit', lambda: rig.permit)
    with pytest.raises(restart.WakeUnproven, match=restart.WAKE_UNPROVEN) as refused:
        _restore(rig, {rig.pane: ('0', rig.name, '')}, proves=False)
    assert refused.value.detail == 'placeholder_unproven' and rig.path.read_bytes() == before
    assert rig.calls == [('locked', rig.sessions.parent, SESSION), ('resume', rig.permit['revision']), 'released']

    assert _refused(rig, monkeypatch, None) == 'history_changed'  # the next ordinary start fences it again


def test_a_crash_after_the_first_write_leaves_the_advanced_seal_for_rebind_reconciliation(rig, monkeypatch):
    def crash(_binding, _record):
        raise RuntimeError('daemon died')

    monkeypatch.setattr(rig.Binding, 'wait_for_frame', crash)
    monkeypatch.setattr(legacy_wake_permit, 'current_permit', lambda: rig.permit)
    sidecar = rig.sidecar.read_bytes()
    with pytest.raises(RuntimeError, match='daemon died'):
        _restore(rig, {rig.pane: ('0', rig.name, '')})

    sealed = read_record(rig.path)
    assert sealed['phase'] == 'hibernated' and sealed['checkpoint'] == {**rig.sealed, 'revision': rig.permit['revision']}
    assert 'wake_receipt' not in sealed and 'replacement_binding' in sealed
    assert rig.sidecar.read_bytes() == sidecar  # the launch sidecar follows only once the pane is proven
    assert rig.calls == [('locked', rig.sessions.parent, SESSION), ('resume', rig.permit['revision']),
                         ('committed', 'hibernated', rig.permit['revision'], False, True), 'released']


def test_a_legacy_permit_never_applies_to_a_receipt_record(rig, monkeypatch):
    taken = []

    @contextmanager
    def legacy(*_):
        taken.append('legacy')
        yield

    monkeypatch.setattr(legacy_codex_owner, 'legacy_exclusion', legacy)
    monkeypatch.setattr(legacy_wake_permit, 'current_permit',
                        lambda: {**rig.saved['binding'], 'session_id': SESSION,
                                 'record_sha256': rig.permit['record_sha256']})
    before = rig.path.read_bytes()
    with pytest.raises(restart.Blocked, match='history_changed') as refused:  # the legacy refusal, unchanged
        _restore(rig, {rig.pane: ('0', rig.name, '')})
    assert not isinstance(refused.value, restart.WakeUnproven)
    assert rig.path.read_bytes() == before and taken == [] and rig.calls == []
    assert rig.proven == [rig.sealed['revision']]  # the receipt's own proof, never a legacy one