from __future__ import annotations

import builtins
from dataclasses import replace
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import sys

import pytest

from agents.models import AgentRuntime, AgentState
from ccbd.keeper_runtime.records import KeeperState
from ccbd.models_runtime.mount import CcbdLease, MountState
from ccbd.services.lifecycle import build_lifecycle
from cli.services.mobile_host import MOBILE_HOST_SERVICE_RECORD_TYPE
from mobile_gateway.project_registry import (
    HOST_PROJECT_REGISTRY_FILENAME,
    HOST_PROJECT_REGISTRY_RECORD_TYPE,
    publish_mobile_gateway_project,
)
from project.identity_store import (
    PROJECT_IDENTITY_FILENAME,
    PROJECT_IDENTITY_RECORD_TYPE,
    PROJECT_IDENTITY_SCHEMA_VERSION,
)
from provider_runtime.helper_manifest import ProviderHelperManifest
from resource_usage import process_roots
from resource_usage.discovery import ResourceProject, resolve_project
from resource_usage.memory import scan_memory
from resource_usage.process_roots import Root, collect_roots
import storage.path_helpers as path_helpers


pytestmark = pytest.mark.skipif(
    sys.platform == 'win32' or not hasattr(os, 'symlink') or not hasattr(os, 'O_NOFOLLOW'),
    reason='POSIX dir_fd/O_NOFOLLOW/symlink semantics required',
)

_PROJECT_ID_A = 'a' * 64
_PROJECT_ID_B = 'b' * 64
_ERROR_KEY_RE = re.compile(r'^[a-z][a-z0-9_]{0,79}$')
_CREDENTIAL_SENTINEL = 'TOP-SECRET-RELAY-PRIVATE-KEY-DO-NOT-READ'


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
    monkeypatch.setattr(path_helpers, 'is_wsl', lambda: False)
    monkeypatch.setattr(path_helpers, '_account_home_dir', lambda: base / 'account-home')


def _ts(iso: str) -> float:
    return datetime.fromisoformat(iso.replace('Z', '+00:00')).timestamp()


def _write_json(path: Path, payload: object, *, mtime: float | None = None) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding='utf-8')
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


def _write_mobile_service(
    mobile_dir: Path,
    *,
    pid: int,
    started_at: str | None = '2026-12-10T10:00:00Z',
    state_dir: Path | str | None = None,
    command_kind: str | None = 'ccb_mobile_host_serve',
    mtime: float | None = None,
) -> Path:
    payload: dict[str, object] = {
        'schema_version': 1,
        'record_type': MOBILE_HOST_SERVICE_RECORD_TYPE,
        'pid': pid,
        'generation': 1,
        'listen': '127.0.0.1:8787',
        'local_gateway_url': 'http://127.0.0.1:8787',
        'gateway_url': 'http://127.0.0.1:8787',
        'route_provider': 'lan',
        'state_dir': str(state_dir if state_dir is not None else mobile_dir),
    }
    if started_at is not None:
        payload['started_at'] = started_at
    if command_kind is not None:
        payload['command_kind'] = command_kind
    return _write_json(mobile_dir / 'service.json', payload, mtime=mtime)


def _write_mobile_credentials(mobile_dir: Path) -> list[Path]:
    files = [
        mobile_dir / 'relay-host-credentials.json',
        mobile_dir / 'pairing-handoff.json',
        mobile_dir / 'devices.json',
        mobile_dir / 'pairing-tokens.jsonl',
        mobile_dir / 'push-tokens.json',
        mobile_dir / 'terminal-tokens.jsonl',
    ]
    for path in files:
        _write_text(path, json.dumps({'secret': _CREDENTIAL_SENTINEL}))
    return files


def _assert_sanitized_errors(errors: dict[str, int], *forbidden_substrings: str) -> None:
    for key, count in errors.items():
        assert isinstance(key, str) and _ERROR_KEY_RE.fullmatch(key), f'unsafe error key: {key!r}'
        assert type(count) is int and count > 0
        for forbidden in forbidden_substrings:
            assert forbidden not in key


def test_real_in_project_layout_collects_all_active_roots_read_only(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    base = tmp_path.resolve()
    project_dir = base / 'repo'
    project = _make_trusted_project(project_dir, project_id=_PROJECT_ID_A)
    ccb_dir = project.ccb_dir
    ccbd_dir = ccb_dir / 'ccbd'

    # Real CCB models for ccbd lease, keeper, and lifecycle (overlapping PIDs deduplicated).
    lease = CcbdLease(
        project_id=_PROJECT_ID_A,
        ccbd_pid=1001,
        socket_path=str(ccbd_dir / 'ccbd.sock'),
        owner_uid=os.getuid(),
        boot_id='boot-1',
        started_at='2026-12-10T09:00:00Z',
        last_heartbeat_at='2026-12-10T10:00:00Z',
        mount_state=MountState.MOUNTED,
        keeper_pid=1002,
    )
    keeper = KeeperState(
        project_id=_PROJECT_ID_A,
        keeper_pid=1002,
        started_at='2026-12-10T08:59:00Z',
        last_check_at='2026-12-10T10:00:00Z',
        state='running',
    )
    lifecycle = build_lifecycle(
        project_id=_PROJECT_ID_A,
        occurred_at='2026-12-10T09:00:05Z',
        desired_state='running',
        phase='mounted',
        generation=1,
        keeper_pid=1002,
        owner_pid=1001,
        last_progress_at='2026-12-10T09:00:10Z',
        socket_path=ccbd_dir / 'ccbd.sock',
    )
    _write_json(ccbd_dir / 'lease.json', lease.to_record(), mtime=_ts('2026-12-10T10:00:00Z'))
    _write_json(ccbd_dir / 'keeper.json', keeper.to_record(), mtime=_ts('2026-12-10T10:00:00Z'))
    _write_json(ccbd_dir / 'lifecycle.json', lifecycle.to_record(), mtime=_ts('2026-12-10T09:00:10Z'))

    # Active Codex agent with runtime.json (v2), helper.json, and dedicated provider-runtime/codex/*.pid.
    coder_runtime = AgentRuntime(
        agent_name='coder',
        state=AgentState.IDLE,
        pid=2001,
        started_at='2026-12-10T09:10:00Z',
        last_seen_at='2026-12-10T10:00:00Z',
        runtime_ref='tmux:%1',
        session_ref='sess-1',
        workspace_path=str(project_dir),
        project_id=_PROJECT_ID_A,
        backend_type='pane-backed',
        queue_depth=0,
        socket_path=None,
        health='healthy',
        provider='codex',
        runtime_root=str(ccb_dir / 'agents' / 'coder' / 'provider-runtime' / 'codex'),
        runtime_pid=2001,
        runtime_generation=1,
    )
    coder_helper = ProviderHelperManifest(
        agent_name='coder',
        runtime_generation=1,
        helper_kind='codex_bridge',
        leader_pid=2002,
        pgid=2002,
        started_at='2026-12-10T09:10:02Z',
        owner_daemon_generation=1,
        state='running',
    )
    _write_json(
        ccb_dir / 'agents' / 'coder' / 'runtime.json',
        coder_runtime.to_record(),
        mtime=_ts('2026-12-10T10:00:00Z'),
    )
    _write_json(
        ccb_dir / 'agents' / 'coder' / 'helper.json',
        coder_helper.to_record(),
        mtime=_ts('2026-12-10T09:10:03Z'),
    )
    codex_rt = ccb_dir / 'agents' / 'coder' / 'provider-runtime' / 'codex'
    _write_text(codex_rt / 'bridge.pid', '2002\n', mtime=_ts('2026-12-10T09:10:01Z'))
    _write_json(
        codex_rt / 'app-server.pid',
        {'pid': 2003, 'generation': 'gen-abc'},
        mtime=_ts('2026-12-10T09:10:04Z'),
    )
    _write_text(codex_rt / 'codex.pid', '2001\n', mtime=_ts('2026-12-10T09:09:59Z'))
    _write_text(codex_rt / 'bridge.log', 'ignored non-pid file\n')

    # Active OMP agent using schema_version=1 and legacy `pid` fallback (runtime_pid=None).
    _write_json(
        ccb_dir / 'agents' / 'reviewer' / 'runtime.json',
        {
            'schema_version': 1,
            'record_type': 'agent_runtime',
            'agent_name': 'Reviewer',
            'project_id': _PROJECT_ID_A,
            'provider': 'omp',
            'state': 'busy',
            'runtime_pid': None,
            'pid': 3001,
            'managed_by': 'ccbd',
            'started_at': '2026-12-10T09:20:00Z',
        },
        mtime=_ts('2026-12-10T09:20:05Z'),
    )

    # Starting without a PID cannot establish complete coverage.
    _write_json(
        ccb_dir / 'agents' / 'planner' / 'runtime.json',
        {
            'schema_version': 2,
            'record_type': 'agent_runtime',
            'agent_name': 'planner',
            'project_id': _PROJECT_ID_A,
            'provider': 'claude',
            'state': 'starting',
            'runtime_pid': None,
            'pid': None,
            'managed_by': 'ccbd',
        },
    )

    # Cleanly stopped Codex agent with residual bridge.pid/codex.pid left by stop_flow -> ignored cleanly.
    _write_json(
        ccb_dir / 'agents' / 'retired' / 'runtime.json',
        {
            'schema_version': 2,
            'record_type': 'agent_runtime',
            'agent_name': 'retired',
            'project_id': _PROJECT_ID_A,
            'provider': 'codex',
            'state': 'stopped',
            'runtime_pid': 9901,
            'pid': 9901,
            'managed_by': 'ccbd',
        },
    )
    retired_codex_rt = ccb_dir / 'agents' / 'retired' / 'provider-runtime' / 'codex'
    _write_text(retired_codex_rt / 'bridge.pid', '9902\n')
    _write_text(retired_codex_rt / 'codex.pid', '9901\n')

    # Shared mobile host bound to this project via projects.json + service.json.
    mobile_dir = base / 'mobile-state'
    mobile_dir.mkdir(parents=True)
    publish_mobile_gateway_project(
        project_id=_PROJECT_ID_A,
        project_root=project_dir,
        ccbd_socket_path=ccbd_dir / 'ccbd.sock',
        registry_path=mobile_dir / HOST_PROJECT_REGISTRY_FILENAME,
    )
    _write_mobile_service(
        mobile_dir,
        pid=4001,
        started_at='2026-12-10T08:00:00Z',
        mtime=_ts('2026-12-10T08:00:05Z'),
    )
    _write_mobile_credentials(mobile_dir)
    monkeypatch.setenv('CCB_MOBILE_HOST_STATE_HOME', str(mobile_dir))

    # Block external probes (subprocess, os.kill, sockets).
    def _forbid(*_args, **_kwargs):
        raise AssertionError('collect_roots must not perform external probes')

    monkeypatch.setattr(subprocess, 'Popen', _forbid)
    monkeypatch.setattr(subprocess, 'run', _forbid)
    monkeypatch.setattr(os, 'kill', _forbid)
    monkeypatch.setattr(socket, 'socket', _forbid)

    project_before = _tree_snapshot(project_dir)
    mobile_before = _tree_snapshot(mobile_dir)

    errors: dict[str, int] = {}
    roots = collect_roots(project, errors)

    assert errors == {'runtime_pid_missing': 1}
    assert _tree_snapshot(project_dir) == project_before
    assert _tree_snapshot(mobile_dir) == mobile_before

    assert set(roots) == {
        # ccbd_pid 1001 deduplicated across lease.json (09:00:00Z) and lifecycle.json (09:00:05Z) -> tighter bound.
        Root(1001, 'core', _ts('2026-12-10T09:00:00Z')),
        # The keeper's own start time is tighter than the lease and lifecycle mtimes.
        Root(1002, 'core', _ts('2026-12-10T08:59:00Z')),
        Root(2001, 'provider', _ts('2026-12-10T09:10:00Z'), agent='coder', provider='codex'),
        # codex.pid claims PID 2001 as helper; memory.py resolves provider+helper same-owner cleanly.
        Root(2001, 'helper', _ts('2026-12-10T09:09:59Z'), agent='coder', provider='codex'),
        # bridge.pid (09:10:01Z) and helper.json (09:10:02Z) deduplicated -> tighter bound.
        Root(2002, 'helper', _ts('2026-12-10T09:10:01Z'), agent='coder', provider='codex'),
        Root(2003, 'helper', _ts('2026-12-10T09:10:04Z'), agent='coder', provider='codex'),
        Root(3001, 'provider', _ts('2026-12-10T09:20:00Z'), agent='reviewer', provider='omp'),
        Root(4001, 'shared', _ts('2026-12-10T08:00:00Z')),
    }


def test_relocated_runtime_root_uses_runtime_root_not_project_ccb_and_supports_fallback_socket(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    base = tmp_path.resolve()
    project_dir = base / 'proj'
    runtime_home = base / 'runtime-home'
    runtime_root = runtime_home / _PROJECT_ID_A
    runtime_root.mkdir(parents=True)
    monkeypatch.setenv('CCB_RUNTIME_STATE_HOME', str(runtime_home))

    (project_dir / '.ccb').mkdir(parents=True)
    _write_json(
        project_dir / '.ccb' / PROJECT_IDENTITY_FILENAME,
        {
            'schema_version': PROJECT_IDENTITY_SCHEMA_VERSION,
            'record_type': PROJECT_IDENTITY_RECORD_TYPE,
            'project_id': _PROJECT_ID_A,
            'project_slug': 'proj-aaaaaaaa',
            'created_at': '2026-12-01T00:00:00Z',
            'bound_root': str(project_dir),
            'binding_epoch': 1,
            'identity_origin': 'new-random',
            'last_bound_at': '2026-12-01T00:00:00Z',
            'legacy_project_ids': [],
        },
    )
    _write_json(
        project_dir / '.ccb' / path_helpers.RUNTIME_ROOT_REF_FILENAME,
        {
            'schema_version': 1,
            'record_type': path_helpers.RUNTIME_ROOT_REF_RECORD_TYPE,
            'project_id': _PROJECT_ID_A,
            'runtime_state_root': str(runtime_root),
            'created_at': '2026-12-01T00:00:00Z',
        },
    )
    _write_json(
        runtime_root / path_helpers.RUNTIME_ROOT_MARKER_FILENAME,
        {
            'schema_version': 1,
            'record_type': path_helpers.RUNTIME_ROOT_RECORD_TYPE,
            'project_id': _PROJECT_ID_A,
            'project_root': str(project_dir),
            'anchor_path': str(project_dir / '.ccb'),
            'runtime_root_path': str(runtime_root),
            'created_at': '2026-12-01T00:00:00Z',
        },
    )

    # Decoy runtime.json inside .ccb must be ignored when runtime root is relocated.
    _write_json(
        project_dir / '.ccb' / 'agents' / 'decoy' / 'runtime.json',
        {
            'schema_version': 2,
            'record_type': 'agent_runtime',
            'agent_name': 'decoy',
            'project_id': _PROJECT_ID_A,
            'provider': 'codex',
            'state': 'idle',
            'runtime_pid': 7777,
        },
    )
    _write_json(
        runtime_root / 'agents' / 'real' / 'runtime.json',
        {
            'schema_version': 2,
            'record_type': 'agent_runtime',
            'agent_name': 'real',
            'project_id': _PROJECT_ID_A,
            'provider': 'claude',
            'state': 'idle',
            'runtime_pid': 5001,
            'started_at': '2026-12-10T11:00:00Z',
        },
        mtime=_ts('2026-12-10T11:00:05Z'),
    )

    # Fallback shortened socket path in ccb-runtime dir.
    mobile_dir = base / 'xdg' / 'ccb' / 'mobile'
    mobile_dir.mkdir(parents=True)
    monkeypatch.setenv('XDG_STATE_HOME', str(base / 'xdg'))
    publish_mobile_gateway_project(
        project_id=_PROJECT_ID_A,
        project_root=project_dir,
        ccbd_socket_path=Path('/tmp/ccb-runtime') / f'ccbd-{_PROJECT_ID_A[:12]}.sock',
        registry_path=mobile_dir / HOST_PROJECT_REGISTRY_FILENAME,
    )
    _write_mobile_service(mobile_dir, pid=5002, started_at='2026-12-10T10:30:00Z', mtime=_ts('2026-12-10T10:30:02Z'))

    resolved = resolve_project(project_dir, project=project_dir)
    assert resolved.trusted is True
    assert resolved.runtime_root == runtime_root

    errors: dict[str, int] = {}
    roots = collect_roots(resolved, errors)
    assert errors == {}
    assert roots == [
        Root(5001, 'provider', _ts('2026-12-10T11:00:00Z'), agent='real', provider='claude'),
        Root(5002, 'shared', _ts('2026-12-10T10:30:00Z')),
    ]


def test_recorded_at_upper_bound_rejects_touched_stale_and_forged_future_timestamps(tmp_path: Path) -> None:
    project = _make_trusted_project(tmp_path / 'proj')
    ccb_dir = project.ccb_dir

    # Touched stale file: mtime is far newer than started_at -> started_at caps recorded_at.
    _write_json(
        ccb_dir / 'agents' / 'stale' / 'runtime.json',
        {
            'schema_version': 2,
            'record_type': 'agent_runtime',
            'agent_name': 'stale',
            'project_id': _PROJECT_ID_A,
            'provider': 'codex',
            'state': 'idle',
            'runtime_pid': 6001,
            'started_at': '2026-01-01T00:00:00Z',
            'last_seen_at': '2026-01-01T02:00:00Z',
        },
        mtime=_ts('2026-12-14T00:00:00Z'),
    )
    # Forged far-future timestamp inside older file -> file mtime caps recorded_at.
    old_mtime = _ts('2026-06-01T00:00:00Z')
    _write_json(
        ccb_dir / 'agents' / 'future' / 'runtime.json',
        {
            'schema_version': 2,
            'record_type': 'agent_runtime',
            'agent_name': 'future',
            'project_id': _PROJECT_ID_A,
            'provider': 'omp',
            'state': 'busy',
            'runtime_pid': 6002,
            'started_at': '2099-01-01T00:00:00Z',
        },
        mtime=old_mtime,
    )
    # Lifecycle keeper adoption updates keeper_pid without changing phase_started_at:
    # owner_pid uses min(mtime, phase_started_at), keeper_pid uses mtime.
    lifecycle_mtime = _ts('2026-12-10T12:00:00Z')
    _write_json(
        ccb_dir / 'ccbd' / 'lifecycle.json',
        build_lifecycle(
            project_id=_PROJECT_ID_A,
            occurred_at='2026-12-10T10:00:00Z',
            desired_state='running',
            phase='mounted',
            generation=2,
            owner_pid=6003,
            keeper_pid=6004,
            last_progress_at='2026-12-10T10:05:00Z',
        ).to_record(),
        mtime=lifecycle_mtime,
    )
    _write_json(
        ccb_dir / 'ccbd' / 'lease.json',
        CcbdLease(
            project_id=_PROJECT_ID_A, ccbd_pid=6003, keeper_pid=6004,
            socket_path=str(ccb_dir / 'ccbd' / 'ccbd.sock'), owner_uid=os.getuid(), boot_id='boot',
            started_at='2026-12-10T10:00:00Z', last_heartbeat_at='2026-12-10T11:00:00Z',
            mount_state=MountState.MOUNTED,
        ).to_record(),
        mtime=lifecycle_mtime,
    )

    errors: dict[str, int] = {}
    roots = collect_roots(project, errors)
    assert errors == {}
    by_pid = {(r.pid, r.role): r.recorded_at for r in roots}
    assert by_pid[(6001, 'provider')] == _ts('2026-01-01T00:00:00Z')
    assert by_pid[(6002, 'provider')] == old_mtime
    assert by_pid[(6003, 'core')] == _ts('2026-12-10T10:00:00Z')
    assert by_pid[(6004, 'core')] == lifecycle_mtime


def test_starting_agent_without_pid_is_not_an_idle_project(tmp_path: Path) -> None:
    project = _make_trusted_project(tmp_path / 'proj')
    _write_json(project.ccb_dir / 'agents' / 'lab' / 'runtime.json', {
        'schema_version': 2, 'record_type': 'agent_runtime', 'project_id': _PROJECT_ID_A,
        'agent_name': 'lab', 'provider': 'codex', 'state': 'starting',
    })
    report = scan_memory(project)
    assert report['coverage'] == 'partial'
    assert report['errors_by_reason'] == {'runtime_pid_missing': 1}
    assert report['process_count'] is None and report['rss_bytes'] is None


@pytest.mark.parametrize('bad_field', [{'phase': {}}, {'desired_state': []}])
def test_malformed_lifecycle_state_cannot_claim_process(tmp_path: Path, bad_field: dict) -> None:
    project = _make_trusted_project(tmp_path / 'proj')
    _write_json(project.ccb_dir / 'ccbd' / 'lifecycle.json', {
        'schema_version': 1, 'record_type': 'ccbd_lifecycle', 'project_id': _PROJECT_ID_A,
        'phase': 'mounted', 'owner_pid': 123, **bad_field,
    })
    errors = {}
    assert collect_roots(project, errors) == []
    assert errors == {'ccbd_metadata_invalid': 1}


def test_codex_independent_helpers_without_runtime_json_and_stopped_app_server(tmp_path: Path) -> None:
    project = _make_trusted_project(tmp_path / 'proj')
    ccb_dir = project.ccb_dir

    # Agent with NO runtime.json, only dedicated provider-runtime/codex/*.pid files (JSON + legacy text).
    orphan_dir = ccb_dir / 'agents' / 'orphan' / 'provider-runtime' / 'codex'
    t1 = _ts('2026-12-10T01:00:00Z')
    t2 = _ts('2026-12-10T01:00:01Z')
    _write_text(orphan_dir / 'bridge.pid', '7001\n', mtime=t1)
    _write_text(orphan_dir / 'app-server.pid', '7002\n', mtime=t2)

    # Stopped Codex agent: bridge.pid/codex.pid are stop_flow residuals (ignored),
    # while app-server.pid (only left behind if live) is still surfaced.
    _write_json(
        ccb_dir / 'agents' / 'stopped_codex' / 'runtime.json',
        {
            'schema_version': 2,
            'record_type': 'agent_runtime',
            'agent_name': 'stopped_codex',
            'project_id': _PROJECT_ID_A,
            'provider': 'codex',
            'state': 'stopped',
            'runtime_pid': 7100,
        },
    )
    stopped_dir = ccb_dir / 'agents' / 'stopped_codex' / 'provider-runtime' / 'codex'
    t3 = _ts('2026-12-10T02:00:00Z')
    _write_text(stopped_dir / 'bridge.pid', '7101\n', mtime=t3)
    _write_text(stopped_dir / 'codex.pid', '7100\n', mtime=t3)
    _write_json(stopped_dir / 'app-server.pid', {'pid': 7102, 'generation': 'live-gen'}, mtime=t3)

    # Active non-Codex agent ignores leftover provider-runtime/codex/*.pid and codex_bridge helper.json.
    _write_json(
        ccb_dir / 'agents' / 'switched' / 'runtime.json',
        {
            'schema_version': 2,
            'record_type': 'agent_runtime',
            'agent_name': 'switched',
            'project_id': _PROJECT_ID_A,
            'provider': 'claude',
            'state': 'idle',
            'runtime_pid': 7200,
            'started_at': '2026-12-10T03:00:00Z',
        },
        mtime=_ts('2026-12-10T03:00:00Z'),
    )
    _write_text(ccb_dir / 'agents' / 'switched' / 'provider-runtime' / 'codex' / 'bridge.pid', '7201\n')
    _write_json(
        ccb_dir / 'agents' / 'switched' / 'helper.json',
        ProviderHelperManifest(
            agent_name='switched',
            runtime_generation=1,
            helper_kind='codex_bridge',
            leader_pid=7201,
            pgid=7201,
            started_at='2026-12-10T02:00:00Z',
            owner_daemon_generation=1,
            state='running',
        ).to_record(),
    )

    errors: dict[str, int] = {}
    roots = collect_roots(project, errors)
    assert errors == {}
    assert set(roots) == {
        Root(7001, 'helper', t1, agent='orphan', provider='codex'),
        Root(7002, 'helper', t2, agent='orphan', provider='codex'),
        Root(7102, 'helper', t3, agent='stopped_codex', provider='codex'),
        Root(7200, 'provider', _ts('2026-12-10T03:00:00Z'), agent='switched', provider='claude'),
    }


def test_inactive_states_produce_empty_roots_without_errors(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    base = tmp_path.resolve()
    project = _make_trusted_project(base / 'proj')
    ccb_dir = project.ccb_dir

    _write_json(
        ccb_dir / 'ccbd' / 'lease.json',
        CcbdLease(
            project_id=_PROJECT_ID_A,
            ccbd_pid=8001,
            socket_path=str(ccb_dir / 'ccbd' / 'ccbd.sock'),
            owner_uid=os.getuid(),
            boot_id='boot',
            started_at='2026-12-10T00:00:00Z',
            last_heartbeat_at='2026-12-10T00:01:00Z',
            mount_state=MountState.UNMOUNTED,
            keeper_pid=8002,
        ).to_record(),
    )
    _write_json(
        ccb_dir / 'ccbd' / 'keeper.json',
        KeeperState(
            project_id=_PROJECT_ID_A,
            keeper_pid=8002,
            started_at='2026-12-10T00:00:00Z',
            last_check_at='2026-12-10T00:01:00Z',
            state='stopped',
        ).to_record(),
    )
    _write_json(
        ccb_dir / 'ccbd' / 'lifecycle.json',
        build_lifecycle(
            project_id=_PROJECT_ID_A,
            occurred_at='2026-12-10T00:01:00Z',
            desired_state='stopped',
            phase='unmounted',
            generation=1,
            owner_pid=8001,
            keeper_pid=8002,
        ).to_record(),
    )
    _write_json(
        ccb_dir / 'agents' / 'failed_agent' / 'runtime.json',
        {
            'schema_version': 2,
            'record_type': 'agent_runtime',
            'agent_name': 'failed_agent',
            'project_id': _PROJECT_ID_A,
            'provider': 'omp',
            'state': 'failed',
            'runtime_pid': 8003,
        },
    )
    _write_json(
        ccb_dir / 'agents' / 'failed_agent' / 'helper.json',
        ProviderHelperManifest(
            agent_name='failed_agent',
            runtime_generation=1,
            helper_kind='codex_bridge',
            leader_pid=8004,
            pgid=8004,
            started_at='2026-12-10T00:00:00Z',
            owner_daemon_generation=1,
            state='stopped',
        ).to_record(),
    )

    # Bound mobile project without service.json (mobile host not running).
    mobile_dir = base / 'mobile'
    mobile_dir.mkdir()
    publish_mobile_gateway_project(
        project_id=_PROJECT_ID_A,
        project_root=project.project_root,
        ccbd_socket_path=ccb_dir / 'ccbd' / 'ccbd.sock',
        registry_path=mobile_dir / HOST_PROJECT_REGISTRY_FILENAME,
    )
    monkeypatch.setenv('CCB_MOBILE_HOST_STATE_HOME', str(mobile_dir))

    errors: dict[str, int] = {}
    assert collect_roots(project, errors) == []
    assert errors == {}


def test_untrusted_and_invalid_project_inputs_rejected(tmp_path: Path) -> None:
    project = _make_trusted_project(tmp_path / 'proj')
    _write_json(
        project.ccb_dir / 'agents' / 'coder' / 'runtime.json',
        {
            'schema_version': 2,
            'record_type': 'agent_runtime',
            'agent_name': 'coder',
            'project_id': _PROJECT_ID_A,
            'provider': 'codex',
            'state': 'idle',
            'runtime_pid': 1234,
        },
    )

    cases = [
        (replace(project, trusted=False), 'project_untrusted'),
        (replace(project, project_id=None), 'project_id_invalid'),
        (replace(project, project_id='not-a-64-hex-id'), 'project_id_invalid'),
        (replace(project, project_id='A' * 64), 'project_id_invalid'),
        (replace(project, identity_status='conflict'), 'project_untrusted'),
        (replace(project, identity_status='symlink'), 'project_untrusted'),
        (replace(project, runtime_status='unsafe'), 'project_untrusted'),
        (replace(project, project_root=Path('relative/path')), 'project_untrusted'),
        (replace(project, ccb_dir=project.project_root / 'other' / '.ccb'), 'project_untrusted'),
        (replace(project, runtime_root=project.project_root / '..' / 'escape'), 'project_untrusted'),
    ]
    for candidate, expected_code in cases:
        errors: dict[str, int] = {}
        assert collect_roots(candidate, errors) == []
        assert expected_code in errors
        _assert_sanitized_errors(errors, str(tmp_path))


def test_foreign_project_id_rejected_and_blocks_agent_helpers(tmp_path: Path) -> None:
    project = _make_trusted_project(tmp_path / 'proj', project_id=_PROJECT_ID_A)
    ccb_dir = project.ccb_dir

    _write_json(
        ccb_dir / 'ccbd' / 'lease.json',
        CcbdLease(
            project_id=_PROJECT_ID_B,
            ccbd_pid=9101,
            socket_path=str(ccb_dir / 'ccbd' / 'ccbd.sock'),
            owner_uid=os.getuid(),
            boot_id='boot',
            started_at='2026-12-10T00:00:00Z',
            last_heartbeat_at='2026-12-10T00:01:00Z',
            mount_state=MountState.MOUNTED,
        ).to_record(),
    )
    _write_json(
        ccb_dir / 'ccbd' / 'keeper.json',
        KeeperState(
            project_id=_PROJECT_ID_B,
            keeper_pid=9102,
            started_at='2026-12-10T00:00:00Z',
            last_check_at='2026-12-10T00:01:00Z',
            state='running',
        ).to_record(),
    )
    _write_json(
        ccb_dir / 'ccbd' / 'lifecycle.json',
        build_lifecycle(
            project_id=_PROJECT_ID_B,
            occurred_at='2026-12-10T00:00:00Z',
            desired_state='running',
            phase='mounted',
            generation=1,
            owner_pid=9103,
        ).to_record(),
    )
    _write_json(
        ccb_dir / 'agents' / 'coder' / 'runtime.json',
        {
            'schema_version': 2,
            'record_type': 'agent_runtime',
            'agent_name': 'coder',
            'project_id': _PROJECT_ID_B,
            'provider': 'codex',
            'state': 'idle',
            'runtime_pid': 9104,
        },
    )
    # Even if bridge.pid / helper.json sit inside the foreign agent dir, foreign runtime.json blocks them.
    _write_text(ccb_dir / 'agents' / 'coder' / 'provider-runtime' / 'codex' / 'bridge.pid', '9105\n')
    _write_json(
        ccb_dir / 'agents' / 'coder' / 'helper.json',
        ProviderHelperManifest(
            agent_name='coder',
            runtime_generation=1,
            helper_kind='codex_bridge',
            leader_pid=9105,
            pgid=9105,
            started_at='2026-12-10T00:00:00Z',
            owner_daemon_generation=1,
            state='running',
        ).to_record(),
    )

    errors: dict[str, int] = {}
    assert collect_roots(project, errors) == []
    assert errors == {'metadata_project_mismatch': 4}


def test_symlinks_hardlinks_fifos_and_untrusted_runtime_paths_never_escape(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    base = tmp_path.resolve()
    outside = base / 'outside-secret'
    outside.mkdir()
    outside_runtime = _write_json(
        outside / 'runtime.json',
        {
            'schema_version': 2,
            'record_type': 'agent_runtime',
            'agent_name': 'escape',
            'project_id': _PROJECT_ID_A,
            'provider': 'codex',
            'state': 'idle',
            'runtime_pid': 9201,
        },
    )
    outside_pid = _write_text(outside / 'bridge.pid', '9202\n')
    outside_codex_dir = outside / 'codex'
    _write_text(outside_codex_dir / 'bridge.pid', '9203\n')

    # 1. Symlinked runtime_root rejected immediately.
    real_proj = _make_trusted_project(base / 'real-proj')
    linked_root = base / 'linked-proj'
    linked_root.symlink_to(real_proj.project_root)
    symlink_project = replace(real_proj, project_root=linked_root, ccb_dir=linked_root / '.ccb', roots=())
    err_sym: dict[str, int] = {}
    assert collect_roots(symlink_project, err_sym) == []
    assert err_sym == {'runtime_root_symlink': 1}

    # 2. Symlinks, hardlinks, FIFOs, and untrusted path fields inside project runtime root.
    project = _make_trusted_project(base / 'proj')
    ccb_dir = project.ccb_dir
    (ccb_dir / 'ccbd').mkdir(parents=True)
    (ccb_dir / 'ccbd' / 'lease.json').symlink_to(outside_runtime)

    # Symlinked agent dir and symlinked runtime.json.
    (ccb_dir / 'agents').mkdir(parents=True)
    (ccb_dir / 'agents' / 'linkdir').symlink_to(outside)
    (ccb_dir / 'agents' / 'linkfile').mkdir()
    (ccb_dir / 'agents' / 'linkfile' / 'runtime.json').symlink_to(outside_runtime)

    # Hardlinked runtime.json (st_nlink == 2) rejected.
    (ccb_dir / 'agents' / 'hardlink').mkdir()
    os.link(outside_runtime, ccb_dir / 'agents' / 'hardlink' / 'runtime.json')

    # Symlinked codex dir, symlinked pid file, hardlinked pid file, and FIFO pid file.
    (ccb_dir / 'agents' / 'codex_sym_dir' / 'provider-runtime').mkdir(parents=True)
    (ccb_dir / 'agents' / 'codex_sym_dir' / 'provider-runtime' / 'codex').symlink_to(outside_codex_dir)

    tricky_codex = ccb_dir / 'agents' / 'tricky' / 'provider-runtime' / 'codex'
    tricky_codex.mkdir(parents=True)
    (tricky_codex / 'bridge.pid').symlink_to(outside_pid)
    os.link(outside_pid, tricky_codex / 'codex.pid')
    _write_text(tricky_codex / 'unrelated.pid', '9204\n')
    if hasattr(os, 'mkfifo'):
        os.mkfifo(tricky_codex / 'app-server.pid')

    # Active runtime.json with untrusted runtime_root/workspace_path/session_file pointing outside:
    # its own PID is collected, and external paths are NEVER opened.
    _write_json(
        ccb_dir / 'agents' / 'safe_agent' / 'runtime.json',
        {
            'schema_version': 2,
            'record_type': 'agent_runtime',
            'agent_name': 'safe_agent',
            'project_id': _PROJECT_ID_A,
            'provider': 'codex',
            'state': 'idle',
            'runtime_pid': 9299,
            'runtime_root': str(outside_codex_dir),
            'workspace_path': str(outside),
            'session_file': str(outside_runtime),
            'socket_path': str(outside / 'evil.sock'),
            'started_at': '2026-12-10T04:00:00Z',
        },
        mtime=_ts('2026-12-10T04:00:00Z'),
    )

    real_open = builtins.open
    real_os_open = os.open
    outside_str = str(outside)

    def _guarded_open(file, *args, **kwargs):
        if outside_str in str(file):
            raise AssertionError(f'unexpected open outside project: {file}')
        return real_open(file, *args, **kwargs)

    def _guarded_os_open(path, *args, **kwargs):
        assert path != 'unrelated.pid'
        if isinstance(path, (str, Path)) and outside_str in str(path):
            raise AssertionError(f'unexpected os.open outside project: {path}')
        return real_os_open(path, *args, **kwargs)

    monkeypatch.setattr(builtins, 'open', _guarded_open)
    monkeypatch.setattr(os, 'open', _guarded_os_open)

    errors: dict[str, int] = {}
    roots = collect_roots(project, errors)

    assert roots == [
        Root(9299, 'provider', _ts('2026-12-10T04:00:00Z'), agent='safe_agent', provider='codex'),
    ]
    assert errors['metadata_symlink'] >= 4
    assert errors['runtime_metadata_invalid'] >= 1
    assert errors['pid_file_invalid'] >= (2 if hasattr(os, 'mkfifo') else 1)
    _assert_sanitized_errors(errors, outside_str, 'outside-secret', 'linkdir', 'hardlink', 'tricky')


def test_mobile_host_never_reads_credentials_and_verifies_project_binding(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    base = tmp_path.resolve()
    project = _make_trusted_project(base / 'proj-a', project_id=_PROJECT_ID_A)
    other_proj = _make_trusted_project(base / 'proj-b', project_id=_PROJECT_ID_B)

    mobile_dir = base / 'mobile-state'
    mobile_dir.mkdir()
    cred_files = _write_mobile_credentials(mobile_dir)
    cred_names = {p.name for p in cred_files}
    monkeypatch.setenv('CCB_MOBILE_HOST_STATE_HOME', str(mobile_dir))

    real_os_open = os.open
    opened_names: list[str] = []

    def _spy_os_open(path, *args, **kwargs):
        name = Path(os.fsdecode(path)).name
        opened_names.append(name)
        assert name not in cred_names, f'credential file must never be opened: {name}'
        return real_os_open(path, *args, **kwargs)

    monkeypatch.setattr(os, 'open', _spy_os_open)

    # 1. Unbound project (only proj-b registered): service.json must not even be opened.
    publish_mobile_gateway_project(
        project_id=_PROJECT_ID_B,
        project_root=other_proj.project_root,
        ccbd_socket_path=other_proj.ccb_dir / 'ccbd' / 'ccbd.sock',
        registry_path=mobile_dir / HOST_PROJECT_REGISTRY_FILENAME,
    )
    _write_mobile_service(mobile_dir, pid=4100)
    errors: dict[str, int] = {}
    assert collect_roots(project, errors) == []
    assert errors == {}
    assert 'service.json' not in opened_names

    # 2. Spoofed project_root (same project_id, wrong directory) -> fails closed.
    _write_json(
        mobile_dir / HOST_PROJECT_REGISTRY_FILENAME,
        {
            'schema_version': 1,
            'record_type': HOST_PROJECT_REGISTRY_RECORD_TYPE,
            'projects': [
                {
                    'project_id': _PROJECT_ID_A,
                    'project_root': str(other_proj.project_root),
                    'ccbd_socket_path': str(project.ccb_dir / 'ccbd' / 'ccbd.sock'),
                }
            ],
        },
    )
    errors = {}
    assert collect_roots(project, errors) == []
    assert errors == {'mobile_host_binding_mismatch': 1}

    # 3. Symlinked project_root in projects.json -> rejected as symlink.
    alias_root = base / 'proj-a-link'
    alias_root.symlink_to(project.project_root)
    _write_json(
        mobile_dir / HOST_PROJECT_REGISTRY_FILENAME,
        {
            'schema_version': 1,
            'record_type': HOST_PROJECT_REGISTRY_RECORD_TYPE,
            'projects': [
                {
                    'project_id': _PROJECT_ID_A,
                    'project_root': str(alias_root),
                    'ccbd_socket_path': str(project.ccb_dir / 'ccbd' / 'ccbd.sock'),
                }
            ],
        },
    )
    errors = {}
    assert collect_roots(project, errors) == []
    assert errors == {'mobile_host_symlink': 1}

    # 4. Foreign ccbd_socket_path -> fails closed.
    _write_json(
        mobile_dir / HOST_PROJECT_REGISTRY_FILENAME,
        {
            'schema_version': 1,
            'record_type': HOST_PROJECT_REGISTRY_RECORD_TYPE,
            'projects': [
                {
                    'project_id': _PROJECT_ID_A,
                    'project_root': str(project.project_root),
                    'ccbd_socket_path': str(other_proj.ccb_dir / 'ccbd' / 'ccbd.sock'),
                }
            ],
        },
    )
    errors = {}
    assert collect_roots(project, errors) == []
    assert errors == {'mobile_host_binding_mismatch': 1}

    # 5. Conflicting duplicate entries for same project_id -> fails closed.
    _write_json(
        mobile_dir / HOST_PROJECT_REGISTRY_FILENAME,
        {
            'schema_version': 1,
            'record_type': HOST_PROJECT_REGISTRY_RECORD_TYPE,
            'projects': [
                {
                    'project_id': _PROJECT_ID_A,
                    'project_root': str(project.project_root),
                    'ccbd_socket_path': str(project.ccb_dir / 'ccbd' / 'ccbd.sock'),
                },
                {
                    'project_id': _PROJECT_ID_A,
                    'project_root': str(other_proj.project_root),
                    'ccbd_socket_path': str(project.ccb_dir / 'ccbd' / 'ccbd.sock'),
                },
            ],
        },
    )
    errors = {}
    assert collect_roots(project, errors) == []
    assert errors == {'mobile_host_binding_mismatch': 1}

    # 6. Valid binding, but service.json state_dir mismatch or bad command_kind -> rejected.
    _write_json(
        mobile_dir / HOST_PROJECT_REGISTRY_FILENAME,
        {
            'schema_version': 1,
            'record_type': HOST_PROJECT_REGISTRY_RECORD_TYPE,
            'projects': [
                {
                    'project_id': _PROJECT_ID_A,
                    'project_root': str(project.project_root),
                    'ccbd_socket_path': str(project.ccb_dir / 'ccbd' / 'ccbd.sock'),
                }
            ],
        },
    )
    with monkeypatch.context() as limited:
        limited.setattr(process_roots, 'MAX_MOBILE_PROJECTS', 0)
        errors = {}
        assert collect_roots(project, errors) == []
        assert errors == {'metadata_limit': 1}
    _write_mobile_service(mobile_dir, pid=4101, command_kind=None)
    errors = {}
    assert collect_roots(project, errors) == []
    assert errors == {'mobile_host_invalid': 1}

    for suffix in (' ', '\ud800'):
        _write_mobile_service(mobile_dir, pid=4101, state_dir=Path(str(mobile_dir) + suffix))
        errors = {}
        assert collect_roots(project, errors) == []
        assert errors == {'mobile_host_invalid': 1}

    _write_mobile_service(mobile_dir, pid=4101, state_dir=base / 'other-mobile')
    errors = {}
    assert collect_roots(project, errors) == []
    assert errors == {'mobile_host_invalid': 1}

    _write_mobile_service(mobile_dir, pid=4101, command_kind='unexpected_cmd')
    errors = {}
    assert collect_roots(project, errors) == []
    assert errors == {'mobile_host_invalid': 1}

    # 7. Symlinked service.json and symlinked mobile state dir -> mobile_host_symlink.
    outside_service = _write_mobile_service(base / 'ext-mobile', pid=4102, state_dir=mobile_dir)
    (mobile_dir / 'service.json').unlink()
    (mobile_dir / 'service.json').symlink_to(outside_service)
    errors = {}
    assert collect_roots(project, errors) == []
    assert errors == {'mobile_host_symlink': 1}

    mobile_link = base / 'mobile-link'
    mobile_link.symlink_to(mobile_dir)
    monkeypatch.setenv('CCB_MOBILE_HOST_STATE_HOME', str(mobile_link))
    errors = {}
    assert collect_roots(project, errors) == []
    assert errors == {'mobile_host_symlink': 1}

    # 8. Relative/traversal env path -> mobile_host_invalid.
    monkeypatch.setenv('CCB_MOBILE_HOST_STATE_HOME', 'relative/../mobile')
    errors = {}
    assert collect_roots(project, errors) == []
    assert errors == {'mobile_host_invalid': 1}


def test_large_registry_loaded_once_and_still_bounded(monkeypatch, tmp_path):
    project = _make_trusted_project(tmp_path / 'proj')
    other = _make_trusted_project(tmp_path / 'other', project_id=_PROJECT_ID_B)
    mobile = tmp_path / 'mobile'
    monkeypatch.setenv('CCB_MOBILE_HOST_STATE_HOME', str(mobile))
    entries = [{'project_id': f'{i:064x}', 'display_name': 'x' * 96} for i in range(2048)]
    entries.append({'project_id': _PROJECT_ID_A, 'project_root': str(project.project_root),
                    'ccbd_socket_path': str(project.ccb_dir / 'ccbd' / 'ccbd.sock')})
    registry = _write_json(mobile / HOST_PROJECT_REGISTRY_FILENAME, {
        'schema_version': 1, 'record_type': HOST_PROJECT_REGISTRY_RECORD_TYPE, 'projects': entries,
    })
    _write_mobile_service(mobile, pid=4101)
    reads = []
    read = process_roots._read_json_nofollow

    def observe(fd, dev, name, **kwargs):
        if name in ('service.json', HOST_PROJECT_REGISTRY_FILENAME):
            reads.append(name)
        return read(fd, dev, name, **kwargs)

    monkeypatch.setattr(process_roots, '_read_json_nofollow', observe)
    snapshot = process_roots.MobileRegistry()
    errors = {}
    assert not collect_roots(other, errors, registry=snapshot)
    roots = collect_roots(project, errors, registry=snapshot)
    assert [(r.role, r.pid) for r in roots] == [('shared', 4101)]
    assert not errors and reads == [HOST_PROJECT_REGISTRY_FILENAME, 'service.json']
    monkeypatch.setattr(process_roots, 'MAX_MOBILE_REGISTRY_BYTES', registry.stat().st_size - 1)
    assert not collect_roots(project, errors)
    assert errors == {'metadata_limit': 1} and reads[-1] == HOST_PROJECT_REGISTRY_FILENAME


def test_invalid_agents_providers_pids_timestamps_and_oversized_files(tmp_path: Path) -> None:
    project = _make_trusted_project(tmp_path / 'proj')
    ccb_dir = project.ccb_dir
    agents_dir = ccb_dir / 'agents'

    # Unsafe/reserved agent directory names must never be descended into.
    for bad_dir in ('all', 'doctor', 'UpperCase', '.hidden', 'bad.name', 'a' * 40):
        _write_json(
            agents_dir / bad_dir / 'runtime.json',
            {
                'schema_version': 2,
                'record_type': 'agent_runtime',
                'agent_name': bad_dir,
                'project_id': _PROJECT_ID_A,
                'provider': 'codex',
                'state': 'idle',
                'runtime_pid': 8100,
            },
        )

    # Valid dir name, bad fields inside runtime.json.
    bad_runtimes = [
        ('mismatch_name', {'agent_name': 'other', 'provider': 'codex', 'state': 'idle', 'runtime_pid': 8101}),
        ('bad_provider', {'agent_name': 'bad_provider', 'provider': 'unknown_cli', 'state': 'idle', 'runtime_pid': 8102}),
        ('bad_state', {'agent_name': 'bad_state', 'provider': 'codex', 'state': 'running', 'runtime_pid': 8103}),
        ('list_state', {'agent_name': 'list_state', 'provider': 'codex', 'state': [], 'runtime_pid': 8103}),
        ('bad_managed', {'agent_name': 'bad_managed', 'provider': 'codex', 'state': 'idle', 'runtime_pid': 8104, 'managed_by': 'manual'}),
        ('bool_pid', {'agent_name': 'bool_pid', 'provider': 'codex', 'state': 'idle', 'runtime_pid': True}),
        ('neg_pid', {'agent_name': 'neg_pid', 'provider': 'codex', 'state': 'idle', 'runtime_pid': -5}),
        ('huge_pid', {'agent_name': 'huge_pid', 'provider': 'codex', 'state': 'idle', 'runtime_pid': 1 << 32}),
        ('naive_ts', {'agent_name': 'naive_ts', 'provider': 'codex', 'state': 'idle', 'runtime_pid': 8105, 'started_at': '2026-12-10T10:00:00'}),
        ('bad_schema', {'schema_version': 99, 'agent_name': 'bad_schema', 'provider': 'codex', 'state': 'idle', 'runtime_pid': 8106}),
    ]
    for name, fields in bad_runtimes:
        payload: dict[str, object] = {
            'schema_version': 2,
            'record_type': 'agent_runtime',
            'project_id': _PROJECT_ID_A,
        }
        payload.update(fields)
        _write_json(agents_dir / name / 'runtime.json', payload)

    # Oversized runtime.json and corrupt/oversized codex *.pid files.
    _write_text(agents_dir / 'oversized' / 'runtime.json', '{' + ' ' * (process_roots.MAX_METADATA_BYTES + 10) + '}')
    _write_text(agents_dir / 'list_state' / 'provider-runtime' / 'codex' / 'bridge.pid', '8103')
    bad_pids = ('', '0\n', '123\n456\n', json.dumps({'pid': True}), '1' * (process_roots.MAX_PID_FILE_BYTES + 10))
    for index, text in enumerate(bad_pids):
        _write_text(agents_dir / f'bad_pids{index}' / 'provider-runtime' / 'codex' / 'bridge.pid', text)

    errors: dict[str, int] = {}
    roots = collect_roots(project, errors)
    assert roots == []
    assert errors['agent_name_invalid'] == 7
    assert errors['provider_invalid'] == 1
    assert errors['runtime_metadata_invalid'] == 9
    assert errors['pid_file_invalid'] == 5
    _assert_sanitized_errors(errors, 'UpperCase', 'unknown_cli', 'bad_pids', str(tmp_path))


def test_bounded_caps_and_permission_denied_degrade_safely(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    project = _make_trusted_project(tmp_path / 'proj')
    ccb_dir = project.ccb_dir

    # Cap agent discovery regardless of unrelated files in each helper directory.
    for index in range(4):
        name = f'agent{index}'
        _write_json(
            ccb_dir / 'agents' / name / 'runtime.json',
            {
                'schema_version': 2,
                'record_type': 'agent_runtime',
                'agent_name': name,
                'project_id': _PROJECT_ID_A,
                'provider': 'codex',
                'state': 'idle',
                'runtime_pid': 8500 + index,
            },
        )
        codex_dir = ccb_dir / 'agents' / name / 'provider-runtime' / 'codex'
        for p_index, filename in enumerate(('bridge.pid', 'app-server.pid', 'other.pid')):
            _write_text(codex_dir / filename, f'{8600 + index * 10 + p_index}\n')

    monkeypatch.setattr(process_roots, 'MAX_AGENTS', 2)

    errors: dict[str, int] = {}
    roots = collect_roots(project, errors)
    assert len(roots) == 6  # 2 agents * (1 provider + 2 known helpers)
    assert errors == {'metadata_limit': 1}

    # PermissionError on a metadata file degrades safely without crashing or leaking paths.
    real_os_open = os.open

    def _deny_lease(path, *args, **kwargs):
        if os.fsdecode(path) == 'lease.json':
            raise PermissionError('/private/secret/lease.json')
        return real_os_open(path, *args, **kwargs)

    _write_json(
        ccb_dir / 'ccbd' / 'lease.json',
        CcbdLease(
            project_id=_PROJECT_ID_A,
            ccbd_pid=8700,
            socket_path=str(ccb_dir / 'ccbd' / 'ccbd.sock'),
            owner_uid=os.getuid(),
            boot_id='boot',
            started_at='2026-12-10T00:00:00Z',
            last_heartbeat_at='2026-12-10T00:01:00Z',
            mount_state=MountState.MOUNTED,
        ).to_record(),
    )
    monkeypatch.setattr(os, 'open', _deny_lease)

    perm_errors: dict[str, int] = {}
    collect_roots(project, perm_errors)
    assert perm_errors['permission_denied'] == 1
    _assert_sanitized_errors(perm_errors, '/private/secret', 'lease.json')
