from __future__ import annotations

from types import SimpleNamespace

import pytest

from agents.models import AgentState
from ccbd import interactive_hibernation_restart as restart
from storage.atomic import atomic_write_json
from terminal_runtime.retained_frame import read_record


@pytest.fixture
def interrupted(tmp_path, monkeypatch):
    path = tmp_path / 'interactive-hibernation.json'
    sidecar = tmp_path / 'sidecar.json'
    socket = str(tmp_path / 'tmux.sock')
    name, launch, pane = 'alpha', 'old-launch', '%2'
    runtime = SimpleNamespace(project_id='project', agent_name=name, provider='codex',
                              workspace_path=str(tmp_path), state=AgentState.STOPPED, desired_state='stopped')
    spec = SimpleNamespace(provider='codex')
    registry = SimpleNamespace(get=lambda _: runtime, spec_for=lambda _: spec)
    layout = SimpleNamespace(project_id='project', project_root=tmp_path, agent_dir=lambda _: tmp_path)
    source = SimpleNamespace(_layout=layout, _registry=registry)
    calls = []

    class Binding:
        uses_pane_terminal = True
        app_server = False
        cwd = tmp_path
        sessions_root = tmp_path

        def __init__(self, rt, own_launch):
            self.runtime = rt
            self.launch = own_launch

        def checkpoint(self, saved):
            return saved

        def restart_command(self, saved):
            return 'exact resume'

        def replace_placeholder(self, record):
            saved = read_record(record)
            assert saved['phase'] == 'hibernated'
            assert saved['replacement_binding']['pane'] == self.runtime.pane_id
            calls.append('replace')

        def wait_for_frame(self, _record):
            calls.append('frame')
            return 123

    monkeypatch.setattr(restart.policy, 'signature', lambda _: 'signature')
    monkeypatch.setattr(restart, '_sidecar_path', lambda *_: sidecar)
    monkeypatch.setattr(restart, 'binding_for', lambda rt, data, _: Binding(rt, data))
    monkeypatch.setattr(restart, 'exited', lambda _: True)
    monkeypatch.setattr(restart, 'build_provider_runtime_backend_ref', lambda **_: {})
    monkeypatch.setattr(restart, '_attached', lambda *_, **kw: kw['launched'])
    atomic_write_json(sidecar, dict(ccb_session_id=launch, pane_id=pane, tmux_socket_path=socket,
                                   codex_resume_id='saved-session'))
    saved = dict(phase='waking', binding=dict(project_id='project', agent=name, provider='codex',
                 pane=pane, socket=socket, launch=launch, cwd=str(tmp_path), signature='signature'),
                 checkpoint=dict(session_id='saved-session', session_path=str(tmp_path / 'session.jsonl'),
                                 revision='original'),
                 frame=dict(cols=10, rows=1, screen='original\n', exit_format=None),
                 ancestry=[[100, 200]], terminal_pid=99, sleep_pane_pid=99)
    atomic_write_json(path, saved)
    return SimpleNamespace(path=path, sidecar=sidecar, socket=socket, pane=pane, name=name,
                           launch=launch, source=source, saved=saved, calls=calls, runtime=runtime)


def restore(rig, listing, *, proves=True):
    return restart.restore_sleep(
        rig.source, rig.name, socket=rig.socket, pane=rig.pane, namespace_ref={},
        proves_pane=lambda socket, pane, launch='': proves and (socket, pane, launch) == (rig.socket, rig.pane, ''),
        list_panes=lambda _: listing,
    )


def test_authenticated_interrupted_wake_repaints_reused_slot(interrupted, monkeypatch):
    rig = interrupted
    monkeypatch.setattr(restart, '_prove_interrupted_codex_wake', lambda *_: rig.saved['checkpoint'])
    atomic_write_json(rig.path, {**rig.saved, 'wake_receipt': {'token': 'validated-by-owner-test'}})
    assert restore(rig, {rig.pane: ('0', rig.name, '')})
    sealed = read_record(rig.path)
    assert sealed['phase'] == 'hibernated'
    assert sealed['checkpoint'] == rig.saved['checkpoint']
    assert sealed['frame'] == rig.saved['frame']
    assert sealed['binding'] == rig.saved['binding']
    assert sealed['terminal_pid'] == sealed['sleep_pane_pid'] == 123
    assert 'replacement_binding' not in sealed
    assert rig.calls == ['replace', 'frame']
    assert 'wake_receipt' not in sealed


@pytest.mark.parametrize('listing,proves', [
    (None, True),
    ({'%2': ('0', 'alpha', ''), '%8': ('0', 'alpha', 'old-launch')}, True),
    ({'%2': ('0', 'alpha', 'old-launch')}, True),
    ({'%2': ('0', 'alpha', '')}, False),
])
def test_unproven_or_competing_pane_keeps_interrupted_record(interrupted, monkeypatch, listing, proves):
    rig = interrupted
    monkeypatch.setattr(restart, '_prove_interrupted_codex_wake', lambda *_: rig.saved['checkpoint'])
    before = rig.path.read_bytes(), rig.sidecar.read_bytes()
    with pytest.raises(restart.WakeUnproven, match=restart.WAKE_UNPROVEN):
        restore(rig, listing, proves=proves)
    assert (rig.path.read_bytes(), rig.sidecar.read_bytes()) == before
    assert rig.calls == []


def test_legacy_waking_record_without_owner_receipt_is_not_rewritten(interrupted):
    rig = interrupted
    before = rig.path.read_bytes(), rig.sidecar.read_bytes()
    with pytest.raises(restart.WakeUnproven, match=restart.WAKE_UNPROVEN) as refused:
        restore(rig, {rig.pane: ('0', rig.name, '')})
    assert refused.value.detail == 'wake_receipt_missing'
    assert (rig.path.read_bytes(), rig.sidecar.read_bytes()) == before
    assert rig.calls == []


@pytest.mark.parametrize('case', ['foreign', 'quiescing', 'bound'])
def test_missing_destination_never_masks_an_unrelated_failure(interrupted, case):
    rig = interrupted
    if case == 'foreign':
        rig.saved['binding']['launch'] = 'different-owner'
    elif case == 'quiescing':
        rig.saved['phase'] = 'quiescing'
    else:
        rig.runtime.pane_id = rig.pane
    atomic_write_json(rig.path, rig.saved)
    assert restart.refuse_unproven_wake(rig.source, rig.name) is None


def test_missing_destination_reports_recognized_wake_without_touching_record(interrupted):
    rig = interrupted
    before = rig.path.read_bytes()
    with pytest.raises(restart.WakeUnproven, match=restart.WAKE_UNPROVEN):
        restart.refuse_unproven_wake(rig.source, rig.name)
    assert rig.path.read_bytes() == before
    assert rig.calls == []


@pytest.mark.parametrize('case', ['restore', 'wrong_digest', 'wrong_session', 'malformed_receipt',
                                  'busy_writer', 'different_revision', 'pending_turn', 'foreign_pane'])
def test_scoped_legacy_exclusion_protects_original_session(interrupted, monkeypatch, case):
    from contextlib import contextmanager
    import hashlib
    from ccbd import legacy_codex_owner, legacy_wake_permit
    from provider_backends.codex import interactive_residency
    from provider_backends.residency.native_pane import NativeConflict

    rig = interrupted
    checkpoint = rig.saved['checkpoint']
    if case == 'malformed_receipt':
        atomic_write_json(rig.path, {**rig.saved, 'wake_receipt': None})
    permit = {**rig.saved['binding'], 'session_id': checkpoint['session_id'],
              'record_sha256': hashlib.sha256(rig.path.read_bytes()).hexdigest()}
    if case == 'wrong_digest':
        permit['record_sha256'] = '0' * 64
    if case == 'wrong_session':
        permit['session_id'] = 'other'
    atomic_write_json(rig.sidecar, {**read_record(rig.sidecar), 'codex_session_id': checkpoint['session_id'],
                                   'codex_session_path': checkpoint['session_path']})
    before = rig.path.read_bytes(), rig.sidecar.read_bytes()
    monkeypatch.setattr(legacy_wake_permit, 'current_permit', lambda: permit)
    binding_for = restart.binding_for

    def with_editor(*args):
        binding = binding_for(*args)
        binding.editor = rig.path.parent / 'editor.sock'
        return binding

    @contextmanager
    def exclusive(*_):
        if case == 'busy_writer':
            raise NativeConflict('writer_busy')
        rig.calls.append('locked')
        yield
        assert read_record(rig.path)['terminal_pid'] == 123
        rig.calls.append('released')

    monkeypatch.setattr(restart, 'binding_for', with_editor)
    monkeypatch.setattr(legacy_codex_owner, 'legacy_exclusion', exclusive)
    revision = {**checkpoint, 'revision': 'changed'} if case == 'different_revision' else checkpoint
    monkeypatch.setattr(interactive_residency, '_inspect_rollout', lambda *_: (revision, case == 'pending_turn'))
    listing = {rig.pane: ('0', 'other' if case == 'foreign_pane' else rig.name, '')}
    if case != 'restore':
        with pytest.raises(restart.Blocked):
            restore(rig, listing)
        assert before == (rig.path.read_bytes(), rig.sidecar.read_bytes())
        assert 'replace' not in rig.calls
        return
    assert restore(rig, listing)
    assert rig.calls == ['locked', 'replace', 'frame', 'released']
    assert read_record(rig.path)['checkpoint'] == checkpoint
    assert read_record(rig.sidecar)['codex_resume_id'] == checkpoint['session_id']
