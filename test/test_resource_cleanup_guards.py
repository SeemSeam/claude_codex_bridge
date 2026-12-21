from __future__ import annotations

import builtins
from dataclasses import replace
import errno
import hashlib
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import sys

import pytest

from project.identity_store import (
    PROJECT_IDENTITY_FILENAME,
    PROJECT_IDENTITY_RECORD_TYPE,
    PROJECT_IDENTITY_SCHEMA_VERSION,
)
from resource_usage import cleanup_guards, process_roots
from resource_usage.cleanup_guards import (
    BLOCKER_REASON_CODES,
    _is_pid_active,
    _kill_zero_same_user_alive,
    cleanup_blockers,
)
from resource_usage.discovery import ResourceProject, resolve_project
from resource_usage.process_source import Memory, ProcessInfo
import storage.path_helpers as path_helpers


pytestmark = pytest.mark.skipif(
    sys.platform == 'win32' or not hasattr(os, 'symlink') or not hasattr(os, 'O_NOFOLLOW'),
    reason='POSIX dir_fd/O_NOFOLLOW/symlink semantics required',
)

_PROJECT_ID_A = 'a' * 64
_PROJECT_ID_B = 'b' * 64
_REASON_KEY_RE = re.compile(r'^[a-z][a-z0-9_]{0,79}$')
_SECRET_SENTINEL = 'SUPER-SECRET-AUTH-TOKEN-NEVER-READ'


class _FakeProcessSource:
    platform = 'linux'

    def __init__(
        self,
        infos: dict[int, ProcessInfo] | None = None,
        errors: dict[int, Exception] | None = None,
    ) -> None:
        self._infos = dict(infos or {})
        self._errors = dict(errors or {})

    def info(self, pid: int) -> ProcessInfo:
        if pid in self._errors:
            raise self._errors[pid]
        if pid in self._infos:
            return self._infos[pid]
        raise ProcessLookupError(errno.ESRCH, 'No such process')

    def children(self, pid: int) -> list[int]:
        raise AssertionError(f'cleanup_blockers must not walk children for pid {pid}')

    def memory(self, pid: int) -> Memory:
        raise AssertionError(f'cleanup_blockers must not sample memory for pid {pid}')


@pytest.fixture(autouse=True)
def _isolated_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    base = tmp_path.resolve()
    for name in (
        'CCB_RUNTIME_STATE_HOME',
        'CCB_MOBILE_HOST_STATE_HOME',
        'XDG_STATE_HOME',
        'WSL_INTEROP',
        'WSL_DISTRO_NAME',
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv('HOME', str(base / 'isolated-home'))
    monkeypatch.setenv('XDG_RUNTIME_DIR', str(base / 'xdg-runtime'))
    monkeypatch.setenv('TMPDIR', str(base / 'tmp'))
    monkeypatch.setattr(path_helpers, 'is_wsl', lambda: False)
    monkeypatch.setattr(path_helpers, '_account_home_dir', lambda: base / 'account-home')
    monkeypatch.setattr(cleanup_guards, '_native_process_source', lambda: _FakeProcessSource())


def _write_json(path: Path, payload: object, *, mtime: float | None = None) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding='utf-8')
    if mtime is not None:
        os.utime(path, (mtime, mtime))
    return path


def _write_jsonl(path: Path, records: list[object], *, mtime: float | None = None) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [
        item if isinstance(item, str) else json.dumps(item)
        for item in records
    ]
    path.write_text('\n'.join(lines) + ('\n' if lines else ''), encoding='utf-8')
    if mtime is not None:
        os.utime(path, (mtime, mtime))
    return path


def _write_text(path: Path, text: str, *, mtime: float | None = None) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding='utf-8')
    if mtime is not None:
        os.utime(path, (mtime, mtime))
    return path


def _make_trusted_project(
    root: Path,
    *,
    project_id: str = _PROJECT_ID_A,
    project_slug: str = 'demo-aaaaaaaa',
) -> ResourceProject:
    project_root = root.resolve()
    ccb_dir = project_root / '.ccb'
    ccb_dir.mkdir(parents=True, exist_ok=True)
    _write_json(
        ccb_dir / PROJECT_IDENTITY_FILENAME,
        {
            'schema_version': PROJECT_IDENTITY_SCHEMA_VERSION,
            'record_type': PROJECT_IDENTITY_RECORD_TYPE,
            'project_id': project_id,
            'project_slug': project_slug,
            'created_at': '2026-12-01T00:00:00Z',
            'bound_root': str(project_root),
            'binding_epoch': 1,
            'identity_origin': 'new-random',
            'last_bound_at': '2026-12-01T00:00:00Z',
            'legacy_project_ids': [],
        },
    )
    resolved = resolve_project(project_root, project=project_root)
    assert resolved.trusted is True
    return resolved


def _tree_snapshot(root: Path) -> dict[str, tuple[str, int, str]]:
    snapshot: dict[str, tuple[str, int, str]] = {}
    for entry in sorted(root.rglob('*')):
        rel = entry.relative_to(root).as_posix()
        if entry.is_symlink():
            snapshot[rel] = ('symlink', 0, os.readlink(entry))
        elif entry.is_dir():
            snapshot[rel] = ('dir', 0, '')
        elif entry.is_file():
            data = entry.read_bytes()
            snapshot[rel] = ('file', len(data), hashlib.sha256(data).hexdigest())
    return snapshot


def _assert_valid_blockers(blockers: dict[str, int], *forbidden: str) -> None:
    for key, count in blockers.items():
        assert isinstance(key, str)
        assert key in BLOCKER_REASON_CODES
        assert _REASON_KEY_RE.fullmatch(key)
        assert type(count) is int and count > 0
        for item in forbidden:
            assert item not in key


def test_trusted_brand_new_and_cleanly_stopped_projects_pass_read_only(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _forbid(*args, **kwargs):
        raise AssertionError(f'forbidden side effect invoked: {args} {kwargs}')

    monkeypatch.setattr(socket, 'socket', _forbid)
    monkeypatch.setattr(subprocess, 'Popen', _forbid)
    monkeypatch.setattr(subprocess, 'run', _forbid)

    # 1. Trusted brand-new project with no runtime records at all MUST pass.
    fresh_root = tmp_path / 'fresh-proj'
    fresh_project = _make_trusted_project(fresh_root)
    before_fresh = _tree_snapshot(fresh_root)
    assert cleanup_blockers(fresh_project) == {}
    assert _tree_snapshot(fresh_root) == before_fresh

    # 2. Cleanly stopped project with terminal ledgers, reused old PID, and untouched auth/history files.
    stopped_root = tmp_path / 'stopped-proj'
    stopped_project = _make_trusted_project(stopped_root)
    ccb = stopped_project.ccb_dir
    old_mtime = 1_700_000_000.0
    reused_pid = 42424

    monkeypatch.setattr(
        cleanup_guards,
        '_native_process_source',
        lambda: _FakeProcessSource(
            infos={
                reused_pid: ProcessInfo(
                    pid=reused_pid,
                    ppid=1,
                    start=999,
                    started_at=old_mtime + 3600.0,
                    name='unrelated',
                )
            }
        ),
    )

    _write_json(
        ccb / 'ccbd' / 'lifecycle.json',
        {
            'schema_version': 2,
            'record_type': 'ccbd_lifecycle',
            'project_id': _PROJECT_ID_A,
            'desired_state': 'stopped',
            'phase': 'unmounted',
            'generation': 2,
            'phase_started_at': '2026-12-01T00:00:00Z',
            'owner_pid': None,
            'keeper_pid': 90001,
        },
        mtime=old_mtime,
    )
    _write_json(
        ccb / 'ccbd' / 'shutdown-intent.json',
        {
            'schema_version': 2,
            'record_type': 'ccbd_shutdown_intent',
            'project_id': _PROJECT_ID_A,
            'requested_at': '2026-12-01T00:00:00Z',
            'requested_by_pid': 90002,
            'reason': 'kill',
        },
    )
    _write_json(
        ccb / 'ccbd' / 'lease.json',
        {
            'schema_version': 2,
            'record_type': 'ccbd_lease',
            'project_id': _PROJECT_ID_A,
            'ccbd_pid': reused_pid,
            'keeper_pid': 90001,
            'mount_state': 'unmounted',
            'socket_path': str(ccb / 'ccbd' / 'ccbd.sock'),
        },
        mtime=old_mtime,
    )
    _write_json(
        ccb / 'ccbd' / 'keeper.json',
        {
            'schema_version': 2,
            'record_type': 'ccbd_keeper',
            'project_id': _PROJECT_ID_A,
            'keeper_pid': 90001,
            'state': 'stopped',
        },
        mtime=old_mtime,
    )
    _write_json(
        ccb / 'ccbd' / 'reload-drain.json',
        {
            'schema_version': 2,
            'record_type': 'ccbd_reload_drain_queue',
            'records': [{'status': 'retired'}, {'status': 'timed_out'}],
        },
    )
    _write_json(
        ccb / 'ccbd' / 'leases' / 'alpha.json',
        {
            'schema_version': 1,
            'record_type': 'delivery_lease',
            'agent_name': 'alpha',
            'inbound_event_id': 'evt_1',
            'lease_state': 'released',
        },
    )
    _write_json(
        ccb / 'ccbd' / 'mailboxes' / 'alpha' / 'mailbox.json',
        {
            'schema_version': 1,
            'record_type': 'mailbox_record',
            'mailbox_id': 'mb_alpha',
            'agent_name': 'alpha',
            'mailbox_state': 'idle',
            'queue_depth': 0,
            'pending_reply_count': 0,
            'active_inbound_event_id': None,
        },
    )
    _write_jsonl(
        ccb / 'ccbd' / 'mailboxes' / 'alpha' / 'inbox.jsonl',
        [
            {'inbound_event_id': 'evt_1', 'status': 'queued', 'event_type': 'task_request'},
            {'inbound_event_id': 'evt_1', 'status': 'consumed', 'event_type': 'task_request'},
        ],
    )
    _write_jsonl(
        ccb / 'ccbd' / 'callbacks' / 'edges.jsonl',
        [
            {'edge_id': 'edge_1', 'state': 'pending'},
            {'edge_id': 'edge_1', 'state': 'done'},
        ],
    )
    _write_jsonl(
        ccb / 'ccbd' / 'active-followups.jsonl',
        [
            {'followup_id': 'fu_1', 'status': 'accepted'},
            {'followup_id': 'fu_1', 'status': 'terminal'},
        ],
    )
    _write_jsonl(
        ccb / 'ccbd' / 'messages' / 'messages.jsonl',
        [
            {'message_id': 'msg_1', 'message_state': 'running'},
            {'message_id': 'msg_1', 'message_state': 'completed'},
        ],
    )
    _write_jsonl(
        ccb / 'ccbd' / 'attempts' / 'attempts.jsonl',
        [
            {'attempt_id': 'att_1', 'attempt_state': 'reply_ready'},
            {'attempt_id': 'att_1', 'attempt_state': 'completed'},
        ],
    )
    _write_jsonl(
        ccb / 'ccbd' / 'targets' / 'group1' / 'jobs.jsonl',
        [
            {'job_id': 'tjob_1', 'status': 'queued'},
            {'job_id': 'tjob_1', 'status': 'cancelled'},
        ],
    )
    _write_json(
        ccb / 'agents' / 'alpha' / 'runtime.json',
        {
            'schema_version': 2,
            'record_type': 'agent_runtime',
            'project_id': _PROJECT_ID_A,
            'agent_name': 'alpha',
            'managed_by': 'ccbd',
            'state': 'stopped',
            'desired_state': 'stopped',
            'pane_state': None,
            'lifecycle_state': 'stopped',
            'queue_depth': 0,
            'pid': None,
            'runtime_pid': None,
        },
    )
    _write_jsonl(
        ccb / 'agents' / 'alpha' / 'jobs.jsonl',
        [
            {'job_id': 'job_1', 'status': 'running'},
            {'job_id': 'job_1', 'status': 'completed'},
        ],
    )
    _write_text(ccb / 'agents' / 'alpha' / 'provider-runtime' / 'codex' / 'bridge.pid', '90099\n')

    # Sensitive history/auth/token files MUST NEVER be opened.
    forbidden_files = (
        _write_text(ccb / 'agents' / 'alpha' / 'provider-state' / 'codex' / 'home' / 'auth.json', _SECRET_SENTINEL),
        _write_text(ccb / 'agents' / 'alpha' / 'provider-state' / 'codex' / 'home' / 'sessions' / 'chat.jsonl', _SECRET_SENTINEL),
        _write_text(ccb / 'agents' / 'alpha' / 'restore.json', '{"conversation_summary": "' + _SECRET_SENTINEL + '"}'),
        _write_text(ccb / 'ccbd' / 'mobile' / 'pairing-tokens.jsonl', _SECRET_SENTINEL),
        _write_text(ccb / 'ccbd' / 'control-plane-token-gen1.json', _SECRET_SENTINEL),
    )
    forbidden_names = {p.name for p in forbidden_files}
    forbidden_paths = {str(p) for p in forbidden_files}

    real_open = builtins.open
    real_os_open = os.open

    def _guard_builtin_open(file, *args, **kwargs):
        if str(file) in forbidden_paths:
            raise AssertionError(f'must not open sensitive file: {file}')
        return real_open(file, *args, **kwargs)

    def _guard_os_open(path, *args, **kwargs):
        text = os.fsdecode(path)
        # The residency guard check opens only provider-state/<provider>/ directories, never their content.
        if text in forbidden_paths or text in forbidden_names or text == 'mobile':
            raise AssertionError(f'must not os.open sensitive path: {text}')
        return real_os_open(path, *args, **kwargs)

    before_stopped = _tree_snapshot(stopped_root)
    with monkeypatch.context() as mp:
        mp.setattr(builtins, 'open', _guard_builtin_open)
        mp.setattr(os, 'open', _guard_os_open)
        assert cleanup_blockers(stopped_project) == {}
    assert _tree_snapshot(stopped_root) == before_stopped


def test_identity_and_relocated_runtime_trust_boundaries(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Missing identity
    no_id_root = tmp_path / 'no-id'
    (no_id_root / '.ccb').mkdir(parents=True)
    missing_proj = resolve_project(no_id_root, project=no_id_root)
    blockers = cleanup_blockers(missing_proj)
    assert blockers == {'project_identity_missing': 1}
    _assert_valid_blockers(blockers, str(tmp_path), _PROJECT_ID_A)

    # Relocated identity
    reloc_root = tmp_path / 'moved-proj'
    (reloc_root / '.ccb').mkdir(parents=True)
    _write_json(
        reloc_root / '.ccb' / PROJECT_IDENTITY_FILENAME,
        {
            'schema_version': PROJECT_IDENTITY_SCHEMA_VERSION,
            'record_type': PROJECT_IDENTITY_RECORD_TYPE,
            'project_id': _PROJECT_ID_A,
            'project_slug': 'moved',
            'created_at': '2026-12-01T00:00:00Z',
            'bound_root': str(tmp_path / 'gone-original-location'),
            'binding_epoch': 1,
            'identity_origin': 'new-random',
            'last_bound_at': '2026-12-01T00:00:00Z',
            'legacy_project_ids': [],
        },
    )
    reloc_proj = resolve_project(reloc_root, project=reloc_root)
    assert cleanup_blockers(reloc_proj) == {'project_identity_relocated': 1}

    # Forged trusted ResourceProject whose on-disk identity was swapped to another project_id
    tampered_root = tmp_path / 'tampered'
    tampered_proj = _make_trusted_project(tampered_root, project_id=_PROJECT_ID_A)
    _write_json(
        tampered_proj.ccb_dir / PROJECT_IDENTITY_FILENAME,
        {
            'schema_version': PROJECT_IDENTITY_SCHEMA_VERSION,
            'record_type': PROJECT_IDENTITY_RECORD_TYPE,
            'project_id': _PROJECT_ID_B,
            'project_slug': 'other',
            'created_at': '2026-12-01T00:00:00Z',
            'bound_root': str(tampered_proj.project_root),
            'binding_epoch': 1,
            'identity_origin': 'new-random',
            'last_bound_at': '2026-12-01T00:00:00Z',
            'legacy_project_ids': [],
        },
    )
    assert cleanup_blockers(tampered_proj) == {'project_identity_conflict': 1}

    # Trusted=False with errors_by_reason on an otherwise ok status -> project_untrusted
    clean_proj = _make_trusted_project(tmp_path / 'flagged')
    flagged_proj = replace(clean_proj, trusted=False, errors_by_reason={'metadata_symlink': 1})
    assert cleanup_blockers(flagged_proj) == {'project_untrusted': 1}

    # Valid relocated runtime root passes; tampering runtime-root.json blocks
    rt_home = (tmp_path / 'rt-home').resolve()
    monkeypatch.setenv('CCB_RUNTIME_STATE_HOME', str(rt_home))
    rel_proj_root = (tmp_path / 'rel-runtime').resolve()
    rel_ccb = rel_proj_root / '.ccb'
    rt_dir = rt_home / _PROJECT_ID_A
    _write_json(
        rel_ccb / PROJECT_IDENTITY_FILENAME,
        {
            'schema_version': PROJECT_IDENTITY_SCHEMA_VERSION,
            'record_type': PROJECT_IDENTITY_RECORD_TYPE,
            'project_id': _PROJECT_ID_A,
            'project_slug': 'rel',
            'created_at': '2026-12-01T00:00:00Z',
            'bound_root': str(rel_proj_root),
            'binding_epoch': 1,
            'identity_origin': 'new-random',
            'last_bound_at': '2026-12-01T00:00:00Z',
            'legacy_project_ids': [],
        },
    )
    _write_json(
        rel_ccb / path_helpers.RUNTIME_ROOT_REF_FILENAME,
        {
            'schema_version': 1,
            'record_type': path_helpers.RUNTIME_ROOT_REF_RECORD_TYPE,
            'project_id': _PROJECT_ID_A,
            'runtime_state_root': str(rt_dir),
        },
    )
    _write_json(
        rt_dir / path_helpers.RUNTIME_ROOT_MARKER_FILENAME,
        {
            'schema_version': 1,
            'record_type': path_helpers.RUNTIME_ROOT_RECORD_TYPE,
            'project_id': _PROJECT_ID_A,
            'project_root': str(rel_proj_root),
            'anchor_path': str(rel_ccb),
            'runtime_root_path': str(rt_dir),
        },
    )
    rel_resolved = resolve_project(rel_proj_root, project=rel_proj_root)
    assert rel_resolved.trusted is True and rel_resolved.runtime_status == 'ok'
    assert cleanup_blockers(rel_resolved) == {}

    (rt_dir / path_helpers.RUNTIME_ROOT_MARKER_FILENAME).unlink()
    assert cleanup_blockers(rel_resolved) == {'project_runtime_untrusted': 1}


def test_stop_intent_online_daemon_sockets_and_no_untrusted_socket_probing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    proj_root = tmp_path / 'daemon-proj'
    project = _make_trusted_project(proj_root)
    ccb = project.ccb_dir
    now_mtime = 1_800_000_000.0
    live_pid = 51515

    monkeypatch.setattr(
        cleanup_guards,
        '_native_process_source',
        lambda: _FakeProcessSource(
            infos={
                live_pid: ProcessInfo(
                    pid=live_pid,
                    ppid=1,
                    start=100,
                    started_at=now_mtime - 30.0,
                    name='python3',
                )
            }
        ),
    )

    # desired_state='running' without active phase -> stop_intent_missing
    _write_json(
        ccb / 'ccbd' / 'lifecycle.json',
        {
            'schema_version': 2,
            'record_type': 'ccbd_lifecycle',
            'project_id': _PROJECT_ID_A,
            'desired_state': 'running',
            'phase': 'unmounted',
        },
    )
    assert cleanup_blockers(project) == {'stop_intent_missing': 1}

    # phase='stopping' with desired_state='stopped' -> daemon_running
    _write_json(
        ccb / 'ccbd' / 'lifecycle.json',
        {
            'schema_version': 2,
            'record_type': 'ccbd_lifecycle',
            'project_id': _PROJECT_ID_A,
            'desired_state': 'stopped',
            'phase': 'stopping',
        },
    )
    assert cleanup_blockers(project) == {'daemon_running': 1}

    # Unmounted lifecycle + unmounted lease with live ccbd_pid + running keeper + reload-handoff
    _write_json(
        ccb / 'ccbd' / 'lifecycle.json',
        {
            'schema_version': 2,
            'record_type': 'ccbd_lifecycle',
            'project_id': _PROJECT_ID_A,
            'desired_state': 'stopped',
            'phase': 'unmounted',
        },
        mtime=now_mtime,
    )
    _write_json(
        ccb / 'ccbd' / 'lease.json',
        {
            'schema_version': 2,
            'record_type': 'ccbd_lease',
            'project_id': _PROJECT_ID_A,
            'ccbd_pid': live_pid,
            'mount_state': 'unmounted',
        },
        mtime=now_mtime,
    )
    _write_json(
        ccb / 'ccbd' / 'keeper.json',
        {
            'schema_version': 2,
            'record_type': 'ccbd_keeper',
            'project_id': _PROJECT_ID_A,
            'keeper_pid': 90011,
            'state': 'running',
        },
    )
    _write_json(
        ccb / 'ccbd' / 'reload-handoff.json',
        {
            'schema_version': 2,
            'record_type': 'ccbd_reload_handoff',
            'project_id': _PROJECT_ID_A,
            'daemon_pid': live_pid,
            'status': 'applying',
        },
    )
    blockers = cleanup_blockers(project)
    assert blockers == {'daemon_running': 3}
    _assert_valid_blockers(blockers, str(tmp_path), _PROJECT_ID_A)

    # Trusted sockets (in-project ccbd.sock + fallback $XDG_RUNTIME_DIR/ccb-runtime/ccbd-<id[:12]>.sock)
    sock_proj = _make_trusted_project(tmp_path / 'sock-proj')
    _write_text(sock_proj.ccb_dir / 'ccbd' / 'ccbd.sock', '')
    xdg_sock_dir = Path(os.environ['XDG_RUNTIME_DIR']) / 'ccb-runtime'
    _write_text(xdg_sock_dir / f'ccbd-{_PROJECT_ID_A[:12]}.sock', '')
    assert cleanup_blockers(sock_proj) == {'daemon_socket_present': 2}

    # Arbitrary socket_path in metadata outside trusted roots MUST NEVER be probed.
    untrusted_proj = _make_trusted_project(tmp_path / 'untrusted-sock-meta', project_id=_PROJECT_ID_B)
    outside_sock_dir = tmp_path / 'outside-attacker' / 'ccb-runtime'
    outside_sock = _write_text(outside_sock_dir / f'ccbd-{_PROJECT_ID_B[:12]}.sock', '')
    _write_json(
        untrusted_proj.ccb_dir / 'ccbd' / 'lease.json',
        {
            'schema_version': 2,
            'record_type': 'ccbd_lease',
            'project_id': _PROJECT_ID_B,
            'ccbd_pid': 90909,
            'mount_state': 'unmounted',
            'socket_path': str(outside_sock),
        },
    )
    real_lstat = os.lstat
    real_os_open = os.open

    def _spy_lstat(path, *args, **kwargs):
        assert 'outside-attacker' not in os.fsdecode(path)
        return real_lstat(path, *args, **kwargs)

    def _spy_os_open(path, *args, **kwargs):
        assert 'outside-attacker' not in os.fsdecode(path)
        return real_os_open(path, *args, **kwargs)

    monkeypatch.setattr(os, 'lstat', _spy_lstat)
    monkeypatch.setattr(os, 'open', _spy_os_open)
    assert cleanup_blockers(untrusted_proj) == {}


def test_pid_liveness_fails_closed_on_uncertainty_and_only_esrch_is_gone(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. Out-of-range / invalid PIDs fail closed without calling os.kill.
    kill_calls: list[tuple[int, int]] = []

    def _record_kill(pid: int, sig: int) -> None:
        kill_calls.append((pid, sig))
        raise ProcessLookupError(errno.ESRCH, 'No such process')

    monkeypatch.setattr(os, 'kill', _record_kill)
    for bad_pid in (0, -1, -999, process_roots._MAX_PID + 1, True):
        assert _kill_zero_same_user_alive(bad_pid) is True
        assert _is_pid_active(bad_pid, recorded_mtime=100.0, process_source=None) is True
    assert kill_calls == []

    # 2. Only ESRCH is known gone; EPERM and unexpected OSError fail closed.
    assert _kill_zero_same_user_alive(12345) is False

    def _raise_eperm(pid: int, sig: int) -> None:
        raise PermissionError(errno.EPERM, 'Operation not permitted')

    monkeypatch.setattr(os, 'kill', _raise_eperm)
    assert _kill_zero_same_user_alive(12345) is True

    def _raise_einval(pid: int, sig: int) -> None:
        raise OSError(errno.EINVAL, 'Invalid argument')

    monkeypatch.setattr(os, 'kill', _raise_einval)
    assert _kill_zero_same_user_alive(12345) is True

    def _raise_esrch_oserror(pid: int, sig: int) -> None:
        raise OSError(errno.ESRCH, 'No such process')

    monkeypatch.setattr(os, 'kill', _raise_esrch_oserror)
    assert _kill_zero_same_user_alive(12345) is False

    # 3. ProcessSource permission/unexpected error fails closed end-to-end in cleanup_blockers.
    project = _make_trusted_project(tmp_path / 'pid-uncertain')
    _write_json(
        project.ccb_dir / 'ccbd' / 'lease.json',
        {
            'schema_version': 2,
            'record_type': 'ccbd_lease',
            'project_id': _PROJECT_ID_A,
            'ccbd_pid': 77777,
            'mount_state': 'unmounted',
        },
    )
    monkeypatch.setattr(
        cleanup_guards,
        '_native_process_source',
        lambda: _FakeProcessSource(errors={77777: PermissionError(errno.EPERM, 'denied')}),
    )
    assert cleanup_blockers(project) == {'daemon_running': 1}

    monkeypatch.setattr(
        cleanup_guards,
        '_native_process_source',
        lambda: _FakeProcessSource(errors={77777: OSError(errno.EIO, 'proc io error')}),
    )
    assert cleanup_blockers(project) == {'daemon_running': 1}


def test_agent_runtime_helper_hibernation_and_codex_pid_blockers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    project = _make_trusted_project(tmp_path / 'agent-proj')
    ccb = project.ccb_dir
    now_mtime = 1_800_000_000.0
    live_helper_pid = 61616

    monkeypatch.setattr(
        cleanup_guards,
        '_native_process_source',
        lambda: _FakeProcessSource(
            infos={
                live_helper_pid: ProcessInfo(
                    pid=live_helper_pid,
                    ppid=1,
                    start=50,
                    started_at=now_mtime - 10.0,
                    name='codex',
                )
            }
        ),
    )

    _write_json(
        ccb / 'agents' / 'alpha' / 'runtime.json',
        {
            'schema_version': 2,
            'record_type': 'agent_runtime',
            'project_id': _PROJECT_ID_A,
            'agent_name': 'alpha',
            'state': 'busy',
            'queue_depth': 2,
        },
    )
    _write_json(ccb / 'agents' / 'beta' / 'hibernation.json', {'state': 'hibernated'})
    _write_json(
        ccb / 'agents' / 'gamma' / 'helper.json',
        {
            'schema_version': 1,
            'record_type': 'provider_helper_manifest',
            'agent_name': 'gamma',
            'state': 'running',
            'leader_pid': 61617,
        },
    )
    _write_text(
        ccb / 'agents' / 'delta' / 'provider-runtime' / 'codex' / 'app-server.pid',
        f'{live_helper_pid}\n',
        mtime=now_mtime,
    )
    _write_text(
        ccb / 'agents' / 'delta' / 'provider-runtime' / 'codex' / 'bridge.pid',
        'not-a-pid\n',
    )
    _write_json(
        ccb / 'agents' / 'foreign' / 'runtime.json',
        {
            'schema_version': 2,
            'record_type': 'agent_runtime',
            'project_id': _PROJECT_ID_B,
            'agent_name': 'foreign',
            'state': 'stopped',
        },
    )
    (ccb / 'agents' / 'BadName').mkdir(parents=True)

    blockers = cleanup_blockers(project)
    assert blockers == {
        'agent_active': 4,
        'pending_queue_items': 1,
        'agent_state_corrupt': 2,
        'metadata_project_mismatch': 1,
    }
    _assert_valid_blockers(blockers, 'alpha', 'beta', 'BadName', _PROJECT_ID_B)


def test_tasks_queues_executions_and_pending_delivery_blockers(tmp_path: Path) -> None:
    project = _make_trusted_project(tmp_path / 'work-proj')
    ccb = project.ccb_dir

    _write_jsonl(ccb / 'agents' / 'alpha' / 'jobs.jsonl', [{'job_id': 'j1', 'status': 'queued'}])
    _write_jsonl(ccb / 'ccbd' / 'targets' / 'team' / 'jobs.jsonl', [{'job_id': 'j2', 'status': 'running'}])
    _write_jsonl(
        ccb / 'ccbd' / 'messages' / 'messages.jsonl',
        [
            {'message_id': 'm1', 'message_state': 'running'},
            {'message_id': 'm2', 'message_state': 'partially_replied'},
        ],
    )
    _write_jsonl(
        ccb / 'ccbd' / 'attempts' / 'attempts.jsonl',
        [
            {'attempt_id': 'a1', 'attempt_state': 'waiting_completion'},
            {'attempt_id': 'a2', 'attempt_state': 'reply_ready'},
        ],
    )
    _write_json(
        ccb / 'ccbd' / 'executions' / 'job_exec.json',
        {
            'schema_version': 3,
            'record_type': 'execution_state',
            'pending_decision': {'kind': 'completed'},
            'pending_items': [],
        },
    )
    _write_json(
        ccb / 'ccbd' / 'leases' / 'alpha.json',
        {
            'schema_version': 1,
            'record_type': 'delivery_lease',
            'agent_name': 'alpha',
            'inbound_event_id': 'evt_1',
            'lease_state': 'acquired',
        },
    )
    _write_json(
        ccb / 'ccbd' / 'mailboxes' / 'alpha' / 'mailbox.json',
        {
            'schema_version': 1,
            'record_type': 'mailbox_record',
            'mailbox_id': 'mb_alpha',
            'agent_name': 'alpha',
            'mailbox_state': 'delivering',
            'queue_depth': 1,
            'pending_reply_count': 2,
        },
    )
    _write_jsonl(
        ccb / 'ccbd' / 'mailboxes' / 'alpha' / 'inbox.jsonl',
        [
            {'inbound_event_id': 'e1', 'status': 'queued', 'event_type': 'task_request'},
            {'inbound_event_id': 'e2', 'status': 'queued', 'event_type': 'task_reply'},
        ],
    )
    _write_json(
        ccb / 'ccbd' / 'reload-drain.json',
        {
            'schema_version': 2,
            'record_type': 'ccbd_reload_drain_queue',
            'records': [{'status': 'waiting'}],
        },
    )
    _write_jsonl(ccb / 'ccbd' / 'callbacks' / 'edges.jsonl', [{'edge_id': 'cb1', 'state': 'child_completed'}])
    _write_jsonl(ccb / 'ccbd' / 'active-followups.jsonl', [{'followup_id': 'fu1', 'status': 'accepted'}])

    blockers = cleanup_blockers(project)
    assert blockers == {
        'pending_jobs_exist': 4,
        'active_executions_exist': 1,
        'pending_queue_items': 4,
        'pending_delivery': 7,
    }
    _assert_valid_blockers(blockers, str(tmp_path), 'job_exec', 'alpha')


def test_ledger_corruption_hardlinks_and_project_mismatch(tmp_path: Path) -> None:
    project = _make_trusted_project(tmp_path / 'corrupt-proj')
    ccb = project.ccb_dir

    # Truncated JSONL + unknown status in jobs.jsonl
    _write_jsonl(
        ccb / 'agents' / 'alpha' / 'jobs.jsonl',
        ['{"job_id":"j1","status":"mystery"}', '{"job_id":'],
    )
    # Hardlinked ledger MUST be rejected as corrupt
    outside = _write_jsonl(tmp_path / 'hardlink-source.jsonl', [{'edge_id': 'e1', 'state': 'done'}])
    (ccb / 'ccbd' / 'callbacks').mkdir(parents=True, exist_ok=True)
    os.link(outside, ccb / 'ccbd' / 'callbacks' / 'edges.jsonl')

    # Corrupt JSON metadata + foreign project_id
    _write_text(ccb / 'ccbd' / 'reload-drain.json', '{broken')
    _write_json(
        ccb / 'ccbd' / 'shutdown-intent.json',
        {
            'schema_version': 2,
            'record_type': 'ccbd_shutdown_intent',
            'project_id': _PROJECT_ID_B,
            'requested_at': '2026-12-01T00:00:00Z',
            'requested_by_pid': 123,
            'reason': 'kill',
        },
    )

    blockers = cleanup_blockers(project)
    assert blockers == {
        'ledger_corrupt': 3,
        'metadata_project_mismatch': 1,
    }
    _assert_valid_blockers(blockers, str(tmp_path), 'hardlink-source', _PROJECT_ID_B)


@pytest.mark.parametrize('bad', [
    {'status': 'completed', 'project_id': _PROJECT_ID_B},
    {'status': 'completed', 'record_type': 'job_record', 'terminal_decision': None},
    {'status': 'unknown'},
])
def test_later_terminal_job_cannot_clear_untrusted_evidence(tmp_path: Path, bad: dict) -> None:
    project = _make_trusted_project(tmp_path / 'ledger')
    _write_jsonl(project.ccb_dir / 'agents' / 'alpha' / 'jobs.jsonl', [
        {'job_id': 'job1', **bad}, {'job_id': 'job1', 'status': 'completed'},
    ])
    assert cleanup_blockers(project).keys() & {'metadata_project_mismatch', 'ledger_corrupt'}


def test_symlinks_bounded_caps_permissions_and_platform_unsupported(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. Symlinks never followed
    sym_proj = _make_trusted_project(tmp_path / 'sym-proj')
    ccb = sym_proj.ccb_dir
    outside_target = _write_json(tmp_path / 'outside-secret.json', {'secret': _SECRET_SENTINEL})
    (ccb / 'ccbd').mkdir(parents=True, exist_ok=True)
    os.symlink(outside_target, ccb / 'ccbd' / 'lease.json')
    (ccb / 'agents').mkdir(parents=True, exist_ok=True)
    os.symlink(tmp_path, ccb / 'agents' / 'escape')
    blockers = cleanup_blockers(sym_proj)
    assert blockers == {'metadata_symlink': 2}
    _assert_valid_blockers(blockers, 'outside-secret', 'escape', _SECRET_SENTINEL)

    # 2. Bounded scan/ledger caps degrade to incomplete_evidence
    cap_proj = _make_trusted_project(tmp_path / 'cap-proj')
    _write_jsonl(
        cap_proj.ccb_dir / 'agents' / 'alpha' / 'jobs.jsonl',
        [
            {'job_id': 'j1', 'status': 'completed'},
            {'job_id': 'j2', 'status': 'completed'},
            {'job_id': 'j3', 'status': 'completed'},
        ],
    )
    monkeypatch.setattr(cleanup_guards, 'MAX_LEDGER_LINES', 2)
    assert cleanup_blockers(cap_proj) == {'incomplete_evidence': 1}
    monkeypatch.setattr(cleanup_guards, 'MAX_LEDGER_LINES', 200_000)

    monkeypatch.setattr(cleanup_guards, 'MAX_TRACKED_IDS', 2)
    assert cleanup_blockers(cap_proj) == {'incomplete_evidence': 1}
    monkeypatch.setattr(cleanup_guards, 'MAX_TRACKED_IDS', 100_000)

    # 3. Unreadable directory -> permission_denied (skip when running as root)
    if hasattr(os, 'geteuid') and os.geteuid() != 0:
        perm_proj = _make_trusted_project(tmp_path / 'perm-proj')
        locked_dir = perm_proj.ccb_dir / 'ccbd'
        locked_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(locked_dir, 0o000)
        try:
            perm_blockers = cleanup_blockers(perm_proj)
            assert perm_blockers == {'permission_denied': 1}
            _assert_valid_blockers(perm_blockers, str(tmp_path), 'perm-proj')
        finally:
            os.chmod(locked_dir, 0o700)

    # 4. Unsupported platform -> platform_unsupported
    monkeypatch.setattr(process_roots, '_SUPPORTS_DIR_FD', False)
    assert cleanup_blockers(cap_proj) == {'platform_unsupported': 1}


def test_retained_residency_guard_blocks_cleanup_without_hibernation_record(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A worker's guard outlives the daemon's hibernation.json; it is the only record of its session."""
    project = _make_trusted_project(tmp_path / 'worker-proj')
    ccb = project.ccb_dir
    agent = ccb / 'agents' / 'alpha'
    state = agent / 'provider-state' / 'claude'
    _write_json(
        agent / 'runtime.json',
        {
            'schema_version': 2,
            'record_type': 'agent_runtime',
            'project_id': _PROJECT_ID_A,
            'agent_name': 'alpha',
            'state': 'stopped',
            'desired_state': 'stopped',
            'pane_state': 'dead',
            'lifecycle_state': 'stopped',
            'queue_depth': 0,
            'pid': None,
            'runtime_pid': None,
        },
    )
    # Native history and credentials beside the guard are never opened.
    forbidden_names = {
        _write_text(state / 'home' / '.claude' / 'projects' / 'p' / 'native-session.jsonl', _SECRET_SENTINEL).name,
        _write_text(state / 'home' / '.credentials.json', _SECRET_SENTINEL).name,
    }
    guard = state / 'residency-guard.json'
    retained = {
        'version': 1,
        'actor': 'alpha',
        'project_id': _PROJECT_ID_A,
        'signature': 's' * 64,
        'phase': 'hibernated',
        'session_id': 'native-session',
        'checkpoint': {'session_id': 'native-session', 'revision': 'r1'},
        'acked': [],
    }
    assert not (agent / 'hibernation.json').exists()
    assert cleanup_blockers(project) == {}

    # 1. A guard that binds a session is restorable worker state, with or without hibernation.json.
    _write_json(guard, retained)
    real_os_open = os.open

    def _guard_os_open(path, *args, **kwargs):
        if os.fsdecode(path) in forbidden_names:
            raise AssertionError(f'must not open sensitive path: {path}')
        return real_os_open(path, *args, **kwargs)

    before = _tree_snapshot(tmp_path / 'worker-proj')
    with monkeypatch.context() as mp:
        mp.setattr(os, 'open', _guard_os_open)
        blockers = cleanup_blockers(project)
    assert blockers == {'agent_active': 1}
    _assert_valid_blockers(blockers, 'alpha', 'native-session', _SECRET_SENTINEL)
    assert _tree_snapshot(tmp_path / 'worker-proj') == before

    # 2. Work accepted on a session without durable history is ambiguous, never fresh.
    _write_json(guard, {**retained, 'phase': 'resident', 'checkpoint': None})
    assert cleanup_blockers(project) == {'agent_active': 1}

    # 3. A daemon hibernation record beside the guard is counted on its own.
    _write_json(agent / 'hibernation.json', {'phase': 'hibernated'})
    assert cleanup_blockers(project) == {'agent_active': 2}
    (agent / 'hibernation.json').unlink()

    # 4. Only a guard that provably binds nothing leaves cleanup free; other entries are ignored.
    _write_json(guard, {**retained, 'phase': 'opening', 'session_id': None, 'checkpoint': None})
    _write_text(state.parent / 'notes.txt', 'not a provider directory')
    assert cleanup_blockers(project) == {}

    # 5. Whatever cannot be proven unbound may name restorable history.
    for content in ('{not json', '["native-session"]'):
        _write_text(guard, content)
        assert cleanup_blockers(project) == {'agent_state_corrupt': 1}
    outside = _write_json(tmp_path / 'outside-guard.json', retained)
    guard.unlink()
    os.link(outside, guard)
    assert cleanup_blockers(project) == {'agent_state_corrupt': 1}
    guard.unlink()
    os.symlink(outside, guard)
    assert cleanup_blockers(project) == {'metadata_symlink': 1}
    guard.unlink()
    _write_json(guard, retained)

    # 6. A provider list cut short, or reached through a symlink, hides nothing.
    other_guard = _write_json(agent / 'provider-state' / 'codex' / 'residency-guard.json', retained)
    monkeypatch.setattr(cleanup_guards, '_MAX_PROVIDER_STATE_ENTRIES', 1)
    assert cleanup_blockers(project) == {'agent_active': 1, 'incomplete_evidence': 1}
    monkeypatch.setattr(cleanup_guards, '_MAX_PROVIDER_STATE_ENTRIES', 64)
    other_guard.unlink()
    other_guard.parent.rmdir()
    os.rename(state, outside.parent / 'moved-claude')
    os.symlink(outside.parent / 'moved-claude', state)
    # The symlink is reported and never followed into the guard it leads to.
    assert cleanup_blockers(project) == {'metadata_symlink': 1}
