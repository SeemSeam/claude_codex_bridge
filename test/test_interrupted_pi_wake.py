"""A schema-3 permit carries a receiptless Pi wake: the journal proof, the lease, the retired cohort and the restore."""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import time
from types import SimpleNamespace as NS

import pytest

from agents.models import AgentState
from ccbd import interactive_hibernation_restart as restart
from ccbd import interrupted_pi_wake as pi_wake
from ccbd import legacy_wake_permit
from provider_backends.pi.interactive_residency import checkpoint
from provider_backends.pi.session import PI_RESTART_SESSION_MARKER, render_restart_command
from provider_backends.residency.native_pane import NativeConflict
from provider_backends.residency.pi import _history_bytes
from provider_backends.residency.wake_receipt import boot_id, process_identity
from storage.atomic import atomic_write_json
from terminal_runtime.retained_frame import read_record

SID = '0199a1b2-3c4d-7e5f-8a9b-001122334455'
BOOT = 'bf911ea9-e161-4a55-a521-6e9421412e80'
OTHER_BOOT = '0199aaaa-bbbb-4ccc-8ddd-eeeeffff0001'
PROJECT, AGENT, LAUNCH = 'project', 'agent2', 'ccb-fixture-pi-8ea7ddb03eae'
sha = lambda data: hashlib.sha256(data).hexdigest()
WRITER = [sys.executable, '-c', 'import os, sys; os.close(os.open(sys.argv[1], os.O_WRONLY))']


def line(row):
    return (json.dumps(row) + '\n').encode('utf-8')


def pair(number, parent, *, model='gpt-5.5', level='high'):
    """The startup metadata Pi repeats on every resume of a journal without messages."""
    return [dict(type='model_change', id=f'm{number}', parentId=parent, timestamp='t', provider='openai-codex',
                 modelId=model),
            dict(type='thinking_level_change', id=f't{number}', parentId=f'm{number}', timestamp='t',
                 thinkingLevel=level)]


def free_pid():
    """A pid no live process holds, leads as a group or serves as a session."""
    held, led = set(), set()
    for directory in Path('/proc').glob('[0-9]*'):
        try:
            fields = (directory / 'stat').read_bytes().rsplit(b')', 1)[1].split()
            held.add(int(directory.name))
            led.update((int(fields[2]), int(fields[3])))
        except (OSError, IndexError):
            continue
    return next(pid for pid in range(3000, 4000) if pid not in held and pid not in led)


class Binding:
    """What the restore hands the helper: a Pi pane terminal over one launch, with the real journal."""

    uses_pane_terminal = True

    def __init__(self, rt, launch, work, sessions, editor, calls=None):
        self.runtime, self.launch = rt, launch
        self.cwd, self.sessions, self.editor = work, sessions, editor
        self.calls = calls if calls is not None else []

    def restart_command(self, saved):
        command = render_restart_command(self.launch['pi_restart_start_cmd_template'],
                                         exact_args='--session ' + saved['session_path'])
        assert command
        self.calls.append(('resume', saved['leaf_id']))
        return command

    def replace_placeholder(self, record):
        committed = read_record(record)  # what the first write of the publication left
        self.calls.append(('committed', committed['phase'], committed['checkpoint']['leaf_id'],
                           committed['checkpoint']['empty_journal_bytes'], 'replacement_binding' in committed))

    def wait_for_frame(self, _record):
        self.calls.append('frame')
        return 123


@pytest.fixture
def rig(tmp_path, monkeypatch):
    """A receiptless Pi wake: the journal grew by exactly one repeated startup pair after its seal."""
    work, sessions = tmp_path / 'work', tmp_path / 'state' / 'sessions'
    work.mkdir()
    sessions.mkdir(parents=True)
    journal = sessions / f'2026-12-31T07-17-06-412Z_{SID}.jsonl'
    header = dict(type='session', version=3, id=SID, timestamp='2026-12-31T07:17:06.412Z', cwd=str(work))
    prefix = b''.join(map(line, [header, *pair(1, None), *pair(2, 't1')]))
    journal.write_bytes(prefix)
    sealed = checkpoint(dict(session_id=SID, session_path=str(journal), leaf_id='t2'), work_dir=work,
                        session_dir=sessions)
    assert sealed['empty_journal_bytes'] == len(prefix)
    history = prefix + b''.join(map(line, pair(3, 't2')))
    journal.write_bytes(history)
    revision, leaf = _history_bytes(history, SID)
    editor = tmp_path / 'ccb-pi-1000-proof' / 'residency.sock'
    editor.parent.mkdir(mode=0o700)
    launch = dict(agent_name=AGENT, ccb_session_id=LAUNCH, provider='pi', pi_restore_enabled=True,
                  pi_explicit_session_control=False, pi_pane_terminal=True, pi_session_id=SID,
                  pi_session_path=str(journal), pi_session_dir=str(sessions), pi_state_dir=str(sessions.parent),
                  pi_home=str(sessions.parent / 'home'), runtime_dir=str(tmp_path / 'runtime'),
                  pi_residency_socket=str(editor),
                  pi_restart_start_cmd_template=f'export PI_OFFLINE=1; exec pi --session-dir {sessions} {PI_RESTART_SESSION_MARKER}')
    saved = dict(phase='waking', runtime_instance_id='old', checkpoint=sealed,
                 binding=dict(project_id=PROJECT, agent=AGENT, provider='pi', pane='%5', socket='/tmp/x.sock',
                              launch=LAUNCH, cwd=str(work), signature='signature'),
                 frame=dict(cols=10, rows=1, screen='original\n', exit_format=None),
                 ancestry=[[11, 500]], terminal_pid=4096, sleep_pane_pid=4096)
    permit = dict(schema=3, project_id=PROJECT, provider='pi', agent=AGENT, launch=LAUNCH, session_id=SID,
                  boot_id=BOOT, lower_ticks=1000, upper_ticks=2000, prefix_bytes=len(prefix),
                  prefix_sha256=sha(prefix), history_sha256=sha(history), revision=revision, leaf_id=leaf,
                  relay_pid=4096, relay_ticks=1000, child_pid=4097, child_ticks=1500, child_pgid=4097,
                  child_sid=4097)
    rt = NS(provider='pi', agent_name=AGENT, project_id=PROJECT, workspace_path=str(work))
    monkeypatch.setattr(pi_wake, 'boot_id', lambda: BOOT)
    return NS(journal=journal, work=work, sessions=sessions, editor=editor, launch=launch, saved=saved,
              sealed=sealed, permit=permit, binding=Binding(rt, launch, work, sessions, editor), rt=rt,
              history=history, prefix=prefix,
              advanced=dict(sealed, revision=revision, leaf_id=leaf, empty_journal_bytes=len(history)))


def excluded(rig, monkeypatch, *, calls):
    """The parts of the exclusion that scan the live machine, replaced by recorders."""
    monkeypatch.setattr(pi_wake, '_retired', lambda *a: calls.append('retired'))
    monkeypatch.setattr(restart, '_prove_endpoints_closed', lambda editor: calls.append('endpoints'))


# --- the journal proof -----------------------------------------------------------------------------


def test_scan_accepts_exactly_the_repeated_pair_after_the_sealed_archive(rig):
    advanced = pi_wake.advanced_checkpoint(rig.history, rig.sealed, rig.permit)

    assert advanced == rig.advanced and advanced != rig.sealed
    assert advanced == checkpoint(advanced, work_dir=rig.work, session_dir=rig.sessions)  # canonical


def _repin(rig, raw, sealed=None):
    """Rewrite the journal to ``raw`` and pin the permit to it, so that only its shape can refuse."""
    try:
        revision, leaf = _history_bytes(raw, SID)
    except ValueError:
        revision, leaf = rig.permit['revision'], rig.permit['leaf_id']
    return {**rig.permit, 'history_sha256': sha(raw), 'revision': revision, 'leaf_id': leaf}, sealed or rig.sealed


def test_scan_refuses_every_other_shape_even_when_the_permit_pins_it(rig):
    header = dict(type='session', version=3, id=SID, timestamp='t', cwd=str(rig.work))
    question = dict(type='message', id='q9', parentId='t2', timestamp='t', message=dict(role='user', content='hi'))
    info = dict(type='session_info', id='s9', parentId='t2', timestamp='t')
    thinking = pair(3, 't2')[1]
    before = [header, *pair(1, None), *pair(2, 't1')]
    shapes = {
        'message_in_prefix': ([header, *pair(1, None), question, *pair(2, 'q9')], dict(rig.sealed, leaf_id='t3')),
        'third_line': ([*before, *pair(3, 't2'), info], rig.sealed),
        'branch_instead_of_the_pair': ([*before, *pair(3, 't1')], rig.sealed),
        'thinking_first': ([*before, thinking], rig.sealed),
        'repeated_model_differs': ([*before, *pair(3, 't2', model='gpt-6')], rig.sealed),
        'repeated_level_differs': ([*before, *pair(3, 't2', level='off')], rig.sealed),
        'id_used_before': ([*before, pair(3, 't2')[0], dict(thinking, id='t1')], rig.sealed),
        'only_the_model_change': ([*before, pair(3, 't2')[0]], rig.sealed),
    }
    for name, (rows, sealed) in shapes.items():
        raw = b''.join(map(line, rows))
        permit, sealed = _repin(rig, raw, sealed)
        with pytest.raises(NativeConflict, match='history_changed'):
            pi_wake.advanced_checkpoint(raw, sealed, permit), name


def test_scan_refuses_a_partial_line_a_changed_prefix_and_a_boundary_that_is_not_the_sealed_one(rig):
    partial = rig.history[:-1]
    with pytest.raises(NativeConflict, match='history_changed'):
        pi_wake.advanced_checkpoint(partial, rig.sealed, {**rig.permit, 'history_sha256': sha(partial)})
    changed = rig.history.replace(b'gpt-5.5', b'gpt-6.6', 1)  # another model in the sealed archive, same length
    permit, _ = _repin(rig, changed)
    with pytest.raises(NativeConflict, match='history_changed'):
        pi_wake.advanced_checkpoint(changed, rig.sealed, permit)
    for size in (rig.permit['prefix_bytes'] - 1, True):
        with pytest.raises(NativeConflict, match='history_changed'):
            pi_wake.advanced_checkpoint(rig.history, rig.sealed, {**rig.permit, 'prefix_bytes': size})
    assert pi_wake.advanced_checkpoint(rig.history, rig.sealed, rig.permit) == rig.advanced


def test_a_legacy_checkpoint_without_a_byte_size_takes_the_boundary_from_the_pinned_archive(rig):
    sealed = {key: value for key, value in rig.sealed.items() if key != 'empty_journal_bytes'}

    assert pi_wake.advanced_checkpoint(rig.history, sealed, rig.permit) == rig.advanced
    with pytest.raises(NativeConflict, match='history_changed'):
        pi_wake.advanced_checkpoint(rig.history, sealed, {**rig.permit, 'prefix_sha256': '0' * 64})


@pytest.mark.parametrize('field', ['revision', 'leaf_id', 'history_sha256', 'prefix_sha256'])
def test_scan_refuses_a_permit_that_pins_something_else(rig, field):
    with pytest.raises(NativeConflict, match='history_changed'):
        pi_wake.advanced_checkpoint(rig.history, rig.sealed, {**rig.permit, field: '0' * 64})


# --- the binding and cohort the permit must name -------------------------------------------------------


@pytest.mark.parametrize('where, key, value, reason', [
    ('launch', 'pi_session_id', 'other', 'session_conflict'),
    ('launch', 'pi_restore_enabled', False, 'session_conflict'),
    ('launch', 'pi_residency_socket', '/tmp/other.sock', 'session_conflict'),
    ('saved', 'phase', 'hibernated', 'pi_identity_unknown'),
    ('saved', 'wake_receipt', {'barrier': 'wake_barrier_v1'}, 'pi_identity_unknown'),
    ('saved', 'sleep_pane_pid', 4095, 'pi_identity_unknown'),
    ('saved', 'ancestry', [[11, 2001]], 'pi_identity_unknown'),
    ('permit', 'child_pgid', 4098, 'pi_identity_unknown'),
    ('permit', 'child_ticks', 2001, 'pi_identity_unknown'),
    ('permit', 'relay_ticks', 999, 'pi_identity_unknown'),
    ('permit', 'boot_id', OTHER_BOOT, 'pi_identity_unknown'),
])
def test_binding_refuses_a_permit_that_does_not_name_this_wake(rig, where, key, value, reason):
    launch = {**rig.launch, key: value} if where == 'launch' else rig.launch
    saved = {**rig.saved, key: value} if where == 'saved' else rig.saved
    permit = {**rig.permit, key: value} if where == 'permit' else rig.permit

    with pytest.raises(NativeConflict, match=reason):
        pi_wake._binding(Binding(rig.rt, launch, rig.work, rig.sessions, rig.editor), saved, permit)
    pi_wake._binding(rig.binding, rig.saved, rig.permit)  # the untouched wake is named


def test_cohort_captures_the_live_relay_and_its_session_leading_child(rig, monkeypatch):
    """A stand-in relay serves the terminal socket and leads one child that leads its own session."""
    monkeypatch.setattr(pi_wake, 'boot_id', boot_id)
    script = """
import os, socket, subprocess, sys
os.umask(0o077); listener = socket.socket(socket.AF_UNIX); listener.bind(sys.argv[1]); listener.listen(4)
child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'], start_new_session=True)
print(child.pid, flush=True); listener.settimeout(.5)
while True:
    try:
        conn, _ = listener.accept(); conn.close()
    except socket.timeout:
        pass
"""
    relay = subprocess.Popen([sys.executable, '-c', script, str(pi_wake.terminal_socket(rig.editor))],
                             stdout=subprocess.PIPE)
    try:
        child_pid = int(relay.stdout.readline())
        saved = {**rig.saved, 'terminal_pid': relay.pid, 'sleep_pane_pid': relay.pid}

        cohort = pi_wake.cohort(rig.binding, saved)

        assert (cohort['relay_pid'], cohort['child_pid']) == (relay.pid, child_pid)
        assert (cohort['relay_ticks'], cohort['child_ticks']) == (process_identity(relay.pid)[1], process_identity(child_pid)[1])
        assert cohort['child_pgid'] == cohort['child_sid'] == child_pid and cohort['editor'] == []
        assert cohort['boot_id'] == boot_id()
        with pytest.raises(NativeConflict, match='pi_identity_unknown'):
            pi_wake.cohort(rig.binding, {**saved, 'sleep_pane_pid': child_pid})
    finally:
        relay.kill()
        relay.wait()


# --- the exclusion: lease, retired cohort, endpoints -----------------------------------------------------


def test_exclusion_holds_the_lease_through_the_block_and_leaves_nothing_behind(rig, monkeypatch):
    calls = []
    excluded(rig, monkeypatch, calls=calls)

    with pi_wake.exclusion(rig.binding, rig.saved, rig.permit) as advanced:
        assert advanced == rig.advanced and calls == ['retired', 'retired', 'endpoints']
        assert rig.binding.calls == [('resume', 't3')]
        writer = subprocess.Popen([*WRITER, str(rig.journal)])
        time.sleep(.4)
        assert writer.poll() is None  # a writer waits on the lease instead of appending
    assert writer.wait(timeout=10) == 0  # released with the block
    assert rig.journal.read_bytes() == rig.history
    with rig.journal.open('rb') as held:  # nothing is leased any more
        assert fcntl.fcntl(held.fileno(), fcntl.F_SETLEASE, fcntl.F_RDLCK) == 0


def test_the_lease_names_a_break_signal_the_kernel_ignores(rig, monkeypatch):
    with pi_wake._lease(rig.journal) as held:
        assert fcntl.fcntl(held, fcntl.F_GETLEASE) == fcntl.F_RDLCK
        assert fcntl.fcntl(held, fcntl.F_GETSIG) == signal.SIGURG
    with monkeypatch.context() as patch:
        patch.delattr(fcntl, 'F_SETSIG')
        with pytest.raises(NativeConflict, match='exclusion_unsupported'):
            with pi_wake._lease(rig.journal):
                pytest.fail('took a lease whose break would signal SIGIO')
    handler = lambda *_: None
    with monkeypatch.context() as patch:
        patch.setattr(signal, 'getsignal', lambda number: handler)
        with pytest.raises(NativeConflict, match='exclusion_unsupported'):
            with pi_wake._lease(rig.journal):
                pytest.fail('took a lease over a SIGURG handler')


def test_a_lease_this_filesystem_cannot_grant_refuses_instead_of_proving_without_it(rig, monkeypatch):
    calls = []
    excluded(rig, monkeypatch, calls=calls)
    original = fcntl.fcntl

    def unsupported(fd, command, *args):
        if command == fcntl.F_SETLEASE:
            raise OSError(95, 'Operation not supported')
        return original(fd, command, *args)

    monkeypatch.setattr(fcntl, 'fcntl', unsupported)
    with pytest.raises(NativeConflict, match='exclusion_unsupported'):
        with pi_wake.exclusion(rig.binding, rig.saved, rig.permit):
            pytest.fail('proved without a lease')
    assert calls == []


def test_a_writer_holding_the_journal_open_refuses_before_any_proof(rig, monkeypatch):
    calls = []
    excluded(rig, monkeypatch, calls=calls)
    with rig.journal.open('ab'):
        with pytest.raises(NativeConflict, match='writer_busy'):
            with pi_wake.exclusion(rig.binding, rig.saved, rig.permit):
                pytest.fail('proved beside a writer')
    assert calls == [] and rig.binding.calls == []


def test_a_lease_broken_during_the_proof_refuses_immediately_before_publication(rig, monkeypatch):
    held, read, writers = [], pi_wake._read, []
    monkeypatch.setattr(pi_wake, '_read', lambda fd: held.append(fd) or read(fd))

    def broken(saved, permit, needles, identity):
        writers.append(subprocess.Popen([*WRITER, str(rig.journal)]))
        deadline = time.monotonic() + 5
        while fcntl.fcntl(held[0], fcntl.F_GETLEASE) == fcntl.F_RDLCK:  # the kernel downgrades a broken lease at once
            assert time.monotonic() < deadline
            time.sleep(.02)

    monkeypatch.setattr(pi_wake, '_retired', broken)
    monkeypatch.setattr(restart, '_prove_endpoints_closed', lambda editor: None)
    with pytest.raises(NativeConflict, match='writer_busy'):
        with pi_wake.exclusion(rig.binding, rig.saved, rig.permit):
            pytest.fail('published beside the writer that broke the lease')
    assert writers[0].wait(timeout=10) == 0


def test_a_journal_replaced_under_the_lease_is_not_the_one_proven(rig, monkeypatch):
    def replaced(saved, permit, needles, identity):
        other = rig.journal.with_name('other.jsonl')
        other.write_bytes(rig.history)
        other.chmod(0o600)
        os.replace(other, rig.journal)

    monkeypatch.setattr(pi_wake, '_retired', replaced)
    monkeypatch.setattr(restart, '_prove_endpoints_closed', lambda editor: None)
    with pytest.raises(NativeConflict, match='history_changed'):
        with pi_wake.exclusion(rig.binding, rig.saved, rig.permit):
            pytest.fail('proved a journal the path no longer names')


def test_the_live_machine_may_hold_nothing_of_the_wake(rig, monkeypatch):
    monkeypatch.setattr(pi_wake, 'boot_id', boot_id)
    identity = (rig.journal.stat().st_dev, rig.journal.stat().st_ino)
    spare = free_pid()
    permit = {**rig.permit, 'boot_id': boot_id(), 'lower_ticks': 1, 'upper_ticks': 1,
              'child_pid': spare, 'child_pgid': spare, 'child_sid': spare}
    needles = pi_wake._needles(rig.binding, rig.saved, permit)
    read = []
    original = Path.read_bytes
    monkeypatch.setattr(Path, 'read_bytes', lambda self: read.append(self.name) or original(self))

    pi_wake._retired(rig.saved, permit, needles, identity)  # nothing of this wake is alive
    assert 'environ' not in read  # environments hold credentials and are never read

    named = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)', f'--session={rig.journal}'])
    try:
        with pytest.raises(NativeConflict, match='pi_owner_alive'):
            pi_wake._retired(rig.saved, permit, needles, identity)
    finally:
        named.kill()
        named.wait()
    holder = subprocess.Popen([sys.executable, '-c', 'import os, time; fd = os.open("/proc/self/fd/0", os.O_RDONLY); time.sleep(60)'],
                              stdin=rig.journal.open('rb'))  # named nowhere, held open twice
    try:
        with pytest.raises(NativeConflict, match='pi_writer_alive'):
            pi_wake._retired(rig.saved, permit, needles, identity)
    finally:
        holder.kill()
        holder.wait()
    me = process_identity(os.getpid())
    for change, reason in [({'relay_pid': me[0], 'relay_ticks': me[1]}, 'pi_process_alive'),
                           ({'child_pid': os.getpgrp(), 'child_pgid': os.getpgrp(), 'child_sid': os.getpgrp()}, 'pi_group_alive'),
                           ({'boot_id': OTHER_BOOT}, 'boot_changed'), ({'upper_ticks': 10 ** 12}, 'pi_window_unknown')]:
        with pytest.raises(NativeConflict, match=reason):
            pi_wake._retired(rig.saved, {**permit, **change}, needles, identity)


def test_descriptors_this_user_may_not_read_are_no_plain_descendant_of_the_relay(rig, monkeypatch):
    monkeypatch.setattr(pi_wake, 'boot_id', boot_id)
    identity = (rig.journal.stat().st_dev, rig.journal.stat().st_ino)
    permit = {**rig.permit, 'boot_id': boot_id(), 'lower_ticks': 1, 'upper_ticks': 1}
    scandir = os.scandir
    monkeypatch.setattr(os, 'scandir', lambda path: (_ for _ in ()).throw(PermissionError())
                        if str(path).endswith('/fd') else scandir(path))

    pi_wake._retired(rig.saved, permit, pi_wake._needles(rig.binding, rig.saved, permit), identity)


def test_both_private_endpoints_must_be_absent_or_refused(rig):
    restart._prove_endpoints_closed(rig.editor)  # absent
    with socket.socket(socket.AF_UNIX) as stale:
        stale.bind(str(rig.editor))
    try:
        restart._prove_endpoints_closed(rig.editor)  # a stale socket file nobody serves
    finally:
        rig.editor.unlink()
    assert not rig.editor.exists()
    rig.editor.write_text('not a socket')
    with pytest.raises(NativeConflict, match='pane_endpoint_unproven'):
        restart._prove_endpoints_closed(rig.editor)
    rig.editor.unlink()
    listener = socket.socket(socket.AF_UNIX)
    listener.bind(str(pi_wake.terminal_socket(rig.editor)))
    listener.listen(1)
    try:
        with pytest.raises(NativeConflict, match='pane_endpoint_alive'):
            restart._prove_endpoints_closed(rig.editor)
    finally:
        listener.close()


def test_preflight_proves_the_live_wake_without_leasing_or_writing(rig, monkeypatch):
    path, sidecar = rig.work / 'interactive-hibernation.json', rig.work / 'sidecar.json'
    atomic_write_json(sidecar, rig.launch)
    atomic_write_json(path, rig.saved)
    live = dict(relay_pid=4096, relay_ticks=1000, child_pid=4097, child_ticks=1500, child_pgid=4097, child_sid=4097,
                boot_id=BOOT, editor=[[4098, 1501]])
    monkeypatch.setattr(pi_wake, 'cohort', lambda binding, saved: live)
    permit = {**rig.permit, 'record_sha256': sha(path.read_bytes()), 'sidecar_sha256': sha(sidecar.read_bytes())}
    monkeypatch.setattr(restart, '_sidecar_path', lambda *_: sidecar)
    monkeypatch.setattr(restart, '_sidecar_binding', lambda *_: rig.binding)
    source = NS(_layout=NS(project_id=PROJECT, agent_dir=lambda _: rig.work),
                _registry=NS(get=lambda _: rig.rt, spec_for=lambda _: NS(provider='pi')))

    proven = pi_wake.preflight(source, AGENT, permit)

    assert proven == dict(checkpoint=rig.advanced, cohort=live) and rig.binding.calls == [('resume', 't3')]
    before = path.read_bytes(), sidecar.read_bytes()
    for field, value, reason in [('child_ticks', 1501, 'pi_cohort_changed'), ('sidecar_sha256', '0' * 64, 'pi_scope_mismatch'),
                                 ('record_sha256', '0' * 64, 'pi_scope_mismatch'), ('agent', 'other', 'pi_scope_mismatch')]:
        with pytest.raises(NativeConflict, match=reason):
            pi_wake.preflight(source, AGENT, {**permit, field: value})
    assert (path.read_bytes(), sidecar.read_bytes()) == before
    with rig.journal.open('rb') as held:  # nothing was leased
        assert fcntl.fcntl(held.fileno(), fcntl.F_SETLEASE, fcntl.F_RDLCK) == 0


# --- the restore transaction -------------------------------------------------------------------------


@pytest.fixture
def stopped(rig, tmp_path, monkeypatch):
    """The start flow's view: a stopped, unbound Pi runtime whose retained record is the waking one."""
    path, sidecar = rig.work / 'interactive-hibernation.json', rig.work / 'sidecar.json'
    rig.launch.update(pane_id='%5', tmux_socket_path=str(rig.work / 'tmux.sock'))
    rig.saved['binding']['socket'] = rig.launch['tmux_socket_path']
    atomic_write_json(sidecar, rig.launch)
    atomic_write_json(path, rig.saved)
    runtime = NS(project_id=PROJECT, agent_name=AGENT, provider='pi', workspace_path=str(rig.work),
                 state=AgentState.STOPPED, desired_state='stopped')
    source = NS(_layout=NS(project_id=PROJECT, project_root=rig.work, agent_dir=lambda _: rig.work),
                _registry=NS(get=lambda _: runtime, spec_for=lambda _: NS(provider='pi')))
    monkeypatch.setattr(restart.policy, 'signature', lambda _: 'signature')
    monkeypatch.setattr(restart, '_sidecar_path', lambda *_: sidecar)
    monkeypatch.setattr(restart, 'binding_for', lambda rt, launch, _: Binding(rt, launch, rig.work, rig.sessions, rig.editor, rig.binding.calls))
    monkeypatch.setattr(restart, 'exited', lambda _: True)
    monkeypatch.setattr(restart, 'build_provider_runtime_backend_ref', lambda **_: {})
    monkeypatch.setattr(restart, '_attached', lambda *_, **kw: kw['launched'])
    monkeypatch.setattr(legacy_wake_permit, 'current_permit', lambda: None)
    permit = {**rig.permit, 'record_sha256': sha(path.read_bytes()), 'sidecar_sha256': sha(sidecar.read_bytes())}
    return NS(rig=rig, path=path, sidecar=sidecar, source=source, permit=permit, pane='%2')


def restore(stopped, *, listing):
    return restart.restore_sleep(stopped.source, AGENT, socket=stopped.rig.launch['tmux_socket_path'], pane=stopped.pane,
                                 namespace_ref={},
                                 proves_pane=lambda s, p, launch='': (s, p, launch) == (stopped.rig.launch['tmux_socket_path'], stopped.pane, ''),
                                 list_panes=lambda _: listing)


def listing(stopped):
    return {stopped.pane: ('0', AGENT, '')}


def test_an_ordinary_start_has_no_proof_of_a_receiptless_pi_wake_and_leaves_it_fenced(stopped, monkeypatch):
    path, sidecar = stopped.path, stopped.sidecar
    before = path.read_bytes(), sidecar.read_bytes()
    for permit, detail in [(None, 'wake_receipt_missing'), ({**stopped.permit, 'schema': 2}, 'pi_scope_mismatch'),
                           ({**stopped.permit, 'record_sha256': '0' * 64}, 'pi_scope_mismatch'),
                           ({**stopped.permit, 'sidecar_sha256': '0' * 64}, 'pi_scope_mismatch')]:
        monkeypatch.setattr(legacy_wake_permit, 'current_permit', lambda permit=permit: permit)
        with pytest.raises(restart.WakeUnproven, match=restart.WAKE_UNPROVEN) as refused:
            restore(stopped, listing=listing(stopped))
        assert refused.value.detail == detail and (path.read_bytes(), sidecar.read_bytes()) == before
    assert stopped.rig.binding.calls == []
    with pytest.raises(restart.WakeUnproven) as refused:  # no authenticated destination at all
        restart.refuse_unproven_wake(stopped.source, AGENT)
    assert refused.value.detail == 'placeholder_unproven' and path.read_bytes() == before[0]


def test_a_named_start_under_the_permit_publishes_the_advanced_checkpoint_as_hibernated(stopped, monkeypatch):
    calls = []
    excluded(stopped.rig, monkeypatch, calls=calls)
    monkeypatch.setattr(legacy_wake_permit, 'current_permit', lambda: stopped.permit)
    rig = stopped.rig

    assert restore(stopped, listing=listing(stopped))

    sealed = read_record(stopped.path)
    assert sealed['phase'] == 'hibernated' and sealed['checkpoint'] == rig.advanced
    assert sealed['frame'] == rig.saved['frame'] and 'replacement_binding' not in sealed
    assert sealed['terminal_pid'] == sealed['sleep_pane_pid'] == 123 and sealed['ancestry'] == [[11, 500]]
    assert read_record(stopped.sidecar)['pi_session_path'] == rig.saved['checkpoint']['session_path']
    assert calls == ['retired', 'retired', 'endpoints']
    assert rig.binding.calls == [('resume', 't3'), ('committed', 'hibernated', 't3', len(rig.history), True), 'frame']
    assert rig.journal.read_bytes() == rig.history  # provider history untouched
    with rig.journal.open('rb') as held:  # the lease died with the start
        assert fcntl.fcntl(held.fileno(), fcntl.F_SETLEASE, fcntl.F_RDLCK) == 0


def test_a_record_that_moved_during_the_proof_is_not_committed(stopped, monkeypatch):
    def moved(*_):
        atomic_write_json(stopped.path, {**stopped.rig.saved, 'terminal_pid': 100, 'sleep_pane_pid': 100})

    monkeypatch.setattr(pi_wake, '_retired', moved)
    monkeypatch.setattr(restart, '_prove_endpoints_closed', lambda editor: None)
    monkeypatch.setattr(legacy_wake_permit, 'current_permit', lambda: stopped.permit)
    with pytest.raises(restart.WakeUnproven, match=restart.WAKE_UNPROVEN) as refused:
        restore(stopped, listing=listing(stopped))
    assert refused.value.detail == 'pi_scope_mismatch'
    sealed = read_record(stopped.path)
    assert sealed['phase'] == 'waking' and sealed['checkpoint'] == stopped.rig.sealed and sealed['terminal_pid'] == 100
    assert not any(isinstance(call, tuple) and call[0] == 'committed' for call in stopped.rig.binding.calls)


def test_a_missing_destination_or_a_retired_cohort_refusal_keeps_the_record(stopped, monkeypatch):
    calls = []
    excluded(stopped.rig, monkeypatch, calls=calls)
    monkeypatch.setattr(legacy_wake_permit, 'current_permit', lambda: stopped.permit)
    before = stopped.path.read_bytes()
    with pytest.raises(restart.WakeUnproven) as refused:
        restore(stopped, listing={stopped.pane: ('0', 'other', '')})
    assert refused.value.detail == 'placeholder_unproven' and stopped.path.read_bytes() == before
    assert stopped.rig.binding.calls == [('resume', 't3')]  # proven, never committed

    def alive(*_):
        raise NativeConflict('pi_process_alive')

    monkeypatch.setattr(pi_wake, '_retired', alive)
    with pytest.raises(restart.WakeUnproven) as refused:
        restore(stopped, listing=listing(stopped))
    assert refused.value.detail == 'pi_process_alive' and stopped.path.read_bytes() == before
    assert not any(isinstance(call, tuple) and call[0] == 'committed' for call in stopped.rig.binding.calls)


def test_a_crash_after_the_first_write_leaves_the_advanced_seal_for_rebind_reconciliation(stopped, monkeypatch):
    excluded(stopped.rig, monkeypatch, calls=[])
    monkeypatch.setattr(legacy_wake_permit, 'current_permit', lambda: stopped.permit)

    def crash(self, _record):
        raise RuntimeError('daemon died')

    monkeypatch.setattr(Binding, 'wait_for_frame', crash)
    with pytest.raises(RuntimeError, match='daemon died'):
        restore(stopped, listing=listing(stopped))

    sealed = read_record(stopped.path)
    assert sealed['phase'] == 'hibernated' and sealed['checkpoint'] == stopped.rig.advanced
    assert 'replacement_binding' in sealed and sealed['binding'] == stopped.rig.saved['binding']
    assert read_record(stopped.sidecar) == stopped.rig.launch  # the launch sidecar follows only once the pane is proven
