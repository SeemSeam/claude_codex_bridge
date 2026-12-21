"""Exercise maintenance through heartbeat and the generated pane command."""
import io
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
from types import SimpleNamespace

import pytest

from ccbd.app import CcbdApp
from ccbd.app_runtime import lifecycle
from ccbd.daemon_process import _ccbd_env
from provider_backends.omp import launcher
from test_magic_context_provider_env import _prepared, _spec
from test_v2_ccbd_socket import _prepare_project


@pytest.fixture
def idle(tmp_path, monkeypatch):
    root = tmp_path / 'project'
    _prepare_project(root, 'worker:fake\n')
    app = CcbdApp(root)
    app.lease = SimpleNamespace(generation=1)
    monkeypatch.setattr(app.mount_manager, 'refresh_heartbeat', lambda **kwargs: app.lease)
    monkeypatch.setattr(lifecycle, '_heartbeat_failures', lambda app: ())
    monkeypatch.setenv('CCB_CCBD_IDLE_TRIM_SECONDS', '30')
    monkeypatch.delenv('CCB_CCBD_PRESSURE_TRIM', raising=False)
    monkeypatch.setenv('CCB_CCBD_IDLE_FULL_HEARTBEAT_INTERVAL_S', '30')
    time = 0
    calls = []
    monkeypatch.setattr(lifecycle, 'monotonic', lambda: time)
    monkeypatch.setattr(lifecycle, '_trim_idle_heap', lambda: calls.append(time))

    def tick(at):
        nonlocal time
        time = at
        app.heartbeat()
        assert app.lease.generation == 1

    return app, tick, calls


def test_one_trim_per_idle_period_even_for_work_between_ticks(idle):
    app, tick, calls = idle
    tick(10)
    tick(39.99)
    assert calls == []
    tick(40)
    tick(500)
    assert calls == [40]
    state = app.dispatcher._state
    state.enqueue('worker', 'new')
    assert state.pop_next('worker') == 'new'
    tick(501)
    tick(530)
    state.mark_active('worker', 'new')
    state.clear_active('worker')
    tick(531)
    tick(560)
    assert calls == [40]
    tick(561)
    assert calls == [40, 561]


@pytest.mark.parametrize('reason', ['queue', 'active', 'execution', 'callback', 'unavailable', 'failure', 'locked', 'late'])
def test_work_or_incomplete_tick_requires_new_quiet_interval(idle, monkeypatch, reason):
    app, tick, calls = idle
    state = app.dispatcher._state
    tick(10)
    with monkeypatch.context() as patch:
        if reason == 'queue':
            state.enqueue('worker', 'first')
            state.enqueue('worker', 'second')
        elif reason == 'active':
            state.mark_active('worker', 'first')
        elif reason == 'execution':
            patch.setitem(app.execution_service._active, 'first', object())
        elif reason == 'callback':
            patch.setattr(app.dispatcher._message_bureau, 'pending_callback_edges', lambda: ('pending',))
        elif reason == 'unavailable':
            def unavailable():
                raise OSError('unavailable')
            patch.setattr(state, 'active_items', unavailable)
        elif reason == 'failure':
            patch.setattr(lifecycle, '_heartbeat_failures', lambda app: ('unavailable',))
        elif reason == 'locked':
            patch.setattr(lifecycle, '_begin_maintenance_tick', lambda app: False)
        elif reason == 'late':
            def admit(app):
                state.enqueue('worker', 'first')
                return ()
            patch.setattr(lifecycle, '_heartbeat_failures', admit)
        tick(40)
        if reason in ('late', 'queue'):
            assert state.pop_next('worker') == 'first'
        if reason == 'queue':
            assert state.pop_next('worker') == 'second'
        if reason == 'active':
            assert state.active_job('worker') == 'first'
            state.clear_active('worker')
    tick(41)
    tick(70)
    assert calls == []
    tick(71)
    assert calls == [71]


@pytest.mark.parametrize('value,seconds', [('0', None), ('1', 30), ('bad', 600), ('9' * 500, 86400)])
def test_idle_trim_bounds_and_disable(idle, monkeypatch, value, seconds):
    _, tick, calls = idle
    monkeypatch.setenv('CCB_CCBD_IDLE_TRIM_SECONDS', value)
    tick(1)
    tick(seconds or 90000)
    assert not calls
    if seconds:
        tick(1 + seconds)
        assert calls == [1 + seconds]


def test_allocator_error_does_not_break_heartbeat_or_spin(idle, monkeypatch):
    _, tick, calls = idle

    def fail():
        calls.append('attempt')
        raise RuntimeError('allocator unavailable')

    monkeypatch.setattr(lifecycle, '_trim_idle_heap', fail)
    tick(1)
    tick(31)
    tick(61)
    assert calls == ['attempt']


@pytest.mark.parametrize('value,enabled,seconds,expected', [
    ('10.0', True, '600', [61]), ('9.99', True, '600', []), ('NaN', True, '600', []),
    ('80', False, '600', []), ('80', True, '0', []), (None, True, '600', []),
])
def test_pressure_only_accelerates_allowed_idle_collection(idle, monkeypatch, value, enabled, seconds, expected):
    _, tick, calls = idle
    reads = []

    def pressure(path, mode):
        reads.append(path)
        if value is None:
            raise PermissionError
        return io.BytesIO(f'some avg10={value} avg60=90.0\n'.encode())

    monkeypatch.setattr(lifecycle, 'sys', SimpleNamespace(platform='linux'))
    monkeypatch.setattr(lifecycle, 'open', pressure, raising=False)
    monkeypatch.setenv('CCB_CCBD_IDLE_TRIM_SECONDS', seconds)
    if enabled:
        monkeypatch.setenv('CCB_CCBD_PRESSURE_TRIM', '1')
    tick(31)
    tick(60)
    assert not reads and not calls
    tick(61)
    tick(62)
    assert calls == expected
    assert reads == (['/proc/pressure/memory'] if enabled and seconds != '0' else [])


@pytest.mark.skipif(os.name != 'posix', reason='POSIX pane command')
@pytest.mark.parametrize('setting,override,expected', [('0', None, '0'), ('120', None, '120'),
                                                      ('0', '45', '45'), ('invalid;exit', None, '300')])
def test_idle_policy_reaches_pane_not_stale_shell(tmp_path: Path, monkeypatch, setting, override, expected):
    key = 'CCB_OMP_IDLE_GC_SECONDS'
    monkeypatch.setenv('CCB_CCBD_IDLE_TRIM_SECONDS', '45')
    monkeypatch.setenv('CCB_OMP_MCP_IDLE_MINUTES', '3')
    monkeypatch.setenv('CCB_CCBD_PRESSURE_TRIM', '1')
    monkeypatch.setenv(key, setting)
    daemon = _ccbd_env(keeper_pid=123)
    assert daemon['CCB_CCBD_IDLE_TRIM_SECONDS'] == '45'
    assert daemon['CCB_CCBD_PRESSURE_TRIM'] == '1'
    monkeypatch.setenv('CCB_OMP_MCP_IDLE_MINUTES', daemon['CCB_OMP_MCP_IDLE_MINUTES'])
    monkeypatch.delenv(key)
    if key in daemon:
        monkeypatch.setenv(key, daemon[key])
    monkeypatch.setenv('HOME', str(tmp_path))
    monkeypatch.setenv('CCB_SOURCE_HOME', str(tmp_path))
    monkeypatch.setattr(launcher, 'collab_enabled', lambda: False)
    monkeypatch.setattr('provider_backends.native_cli_support.launcher.materialize_native_login_state',
                        lambda *args, **kwargs: None)
    probe = ('import json,os,sys; '
             'config=json.load(open(sys.argv[sys.argv.index("--config")+1])); '
             f'print(json.dumps([os.getenv({key!r}),config.get("mcp")]))')
    monkeypatch.setenv('OMP_START_CMD', shlex.join([sys.executable, '-c', probe]))
    spec = _spec('omp')
    if override:
        spec.env[key] = override
        spec.env['CCB_OMP_MCP_IDLE_MINUTES'] = '0'
    cmd = launcher.build_runtime_launcher().build_start_cmd(
        SimpleNamespace(restore=False), spec, tmp_path / 'runtime', 'synthetic',
        prepared_state=_prepared('omp', tmp_path),
    )
    result = subprocess.run(['/bin/sh', '-c', cmd], cwd=tmp_path, capture_output=True, text=True,
                            env={key: '999', 'PATH': os.defpath}, timeout=5)
    assert result.returncode == 0
    assert json.loads(result.stdout) == [expected, None if override else {'idleStopMinutes': 3}]
