from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
import hashlib
import os

from ccbd.services.project_namespace_pane import ProjectNamespacePaneRecord
from ccbd.services.project_namespace_runtime import materialize_topology
from ccbd.services.project_namespace_runtime.sidebar_helper import (
    SIDEBAR_ENV_PATH,
    complete_sidebar_launch_args,
    missing_sidebar_respawn_args,
    resolve_sidebar_helper,
    sidebar_helper_fingerprint,
    sidebar_respawn_args,
)


def test_resolve_sidebar_helper_prefers_explicit_env_path(tmp_path: Path) -> None:
    helper = tmp_path / 'custom-sidebar'
    helper.write_text('#!/bin/sh\n', encoding='utf-8')
    helper.chmod(0o755)

    resolution = resolve_sidebar_helper(
        env={SIDEBAR_ENV_PATH: str(helper)},
        which=lambda name: None,
        script_root=tmp_path / 'repo',
    )

    assert resolution.path == str(helper)
    assert resolution.source == SIDEBAR_ENV_PATH


def test_resolve_sidebar_helper_finds_repository_bin(tmp_path: Path) -> None:
    helper = tmp_path / 'repo' / 'bin' / 'ccb-agent-sidebar'
    helper.parent.mkdir(parents=True)
    helper.write_text('#!/bin/sh\n', encoding='utf-8')
    helper.chmod(0o755)

    resolution = resolve_sidebar_helper(
        env={},
        which=lambda name: None,
        script_root=tmp_path / 'repo',
    )

    assert resolution.path == str(helper)
    assert resolution.source == 'script_root_bin'


def test_resolve_sidebar_helper_uses_path_as_last_discovery_source(tmp_path: Path) -> None:
    resolution = resolve_sidebar_helper(
        env={},
        which=lambda name: '/usr/local/bin/ccb-agent-sidebar',
        script_root=tmp_path / 'repo',
    )

    assert resolution.path == '/usr/local/bin/ccb-agent-sidebar'
    assert resolution.source == 'PATH'


def test_sidebar_respawn_args_replaces_symbolic_binary_with_resolved_path(tmp_path: Path) -> None:
    helper = tmp_path / 'ccb-agent-sidebar'
    helper.write_text('#!/bin/sh\n', encoding='utf-8')
    helper.chmod(0o755)

    args = sidebar_respawn_args(
        ('ccb-agent-sidebar', '--pane-window', 'main'),
        env={SIDEBAR_ENV_PATH: str(helper)},
        which=lambda name: None,
        script_root=tmp_path / 'repo',
    )

    assert args == (str(helper), '--pane-window', 'main')


def test_sidebar_respawn_args_falls_back_to_visible_keepalive_message(tmp_path: Path) -> None:
    args = sidebar_respawn_args(
        ('ccb-agent-sidebar', '--pane-window', 'main'),
        env={},
        which=lambda name: None,
        script_root=tmp_path / 'repo',
    )

    assert args[:2] == ('sh', '-lc')
    assert 'CCB sidebar helper unavailable' in args[2]
    assert 'while :; do sleep 3600; done' in args[2]
    assert missing_sidebar_respawn_args()[0] == 'sh'


def test_sidebar_helper_fingerprint_tracks_runtime_binary_behind_source_wrapper(tmp_path: Path) -> None:
    root = tmp_path / 'repo'
    wrapper = root / 'bin' / 'ccb-agent-sidebar'
    runtime_binary = root / 'tools' / 'ccb-agent-sidebar' / 'target' / 'release' / 'ccb-agent-sidebar'
    wrapper.parent.mkdir(parents=True)
    runtime_binary.parent.mkdir(parents=True)
    wrapper.write_text('#!/bin/sh\n# CCB_AGENT_SIDEBAR_WRAPPER\n', encoding='utf-8')
    wrapper.chmod(0o755)
    runtime_binary.write_bytes(b'old-sidebar')

    first = sidebar_helper_fingerprint(env={}, which=lambda name: None, script_root=root)
    runtime_binary.write_bytes(b'new-sidebar')
    second = sidebar_helper_fingerprint(env={}, which=lambda name: None, script_root=root)

    assert first is not None
    assert second is not None
    assert first != second


def test_changed_sidebar_helper_respawns_only_sidebar_pane(monkeypatch, tmp_path: Path) -> None:
    pane_options = {'%1': {'@ccb_sidebar_helper_id': 'sha256:old'}}
    respawns: list[tuple[str, tuple[str, ...], str]] = []

    class Backend:
        def set_pane_user_option(self, pane_id: str, key: str, value: str) -> None:
            pane_options.setdefault(pane_id, {})[key] = value

    backend = Backend()
    controller = SimpleNamespace(
        _project_id='project-1',
        _layout=SimpleNamespace(project_root=tmp_path, ccbd_socket_path='/tmp/proj/.ccb/ccbd/ccbd.sock'),
    )
    sidebar = SimpleNamespace(launch_args=('ccb-agent-sidebar', '--pane-window', 'main'))
    topology_plan = SimpleNamespace(windows=(SimpleNamespace(name='main', sidebar=sidebar),))

    monkeypatch.setattr(materialize_topology, 'sidebar_helper_fingerprint', lambda: 'sha256:new')
    monkeypatch.setattr(materialize_topology, '_list_panes_by_user_options', lambda *_args, **_kwargs: ['%1'])
    monkeypatch.setattr(
        materialize_topology,
        'inspect_project_namespace_pane',
        lambda _backend, pane_id: ProjectNamespacePaneRecord(
            pane_id=pane_id,
            session_name='ccb-project',
            window_name='main',
            role='sidebar',
            slot_key='sidebar:main',
            ccb_window='main',
            sidebar_instance='main',
            project_id='project-1',
            managed_by='ccbd',
            namespace_epoch=7,
            alive=True,
        ),
    )
    monkeypatch.setattr(
        materialize_topology,
        '_pane_option',
        lambda _backend, pane_id, key: pane_options.get(pane_id, {}).get(key, ''),
    )
    monkeypatch.setattr(
        materialize_topology,
        '_respawn_sidebar',
        lambda _backend, pane_id, args, *, cwd, ccbd_socket_path, pane_window: respawns.append(
            (pane_id, args, cwd, ccbd_socket_path, pane_window)
        ),
    )

    materialize_topology.refresh_topology_sidebar_helpers(
        controller,
        backend,
        topology_plan=topology_plan,
        tmux_session_name='ccb-project',
        namespace_epoch=7,
    )
    materialize_topology.refresh_topology_sidebar_helpers(
        controller,
        backend,
        topology_plan=topology_plan,
        tmux_session_name='ccb-project',
        namespace_epoch=7,
    )

    assert respawns == [
        ('%1', sidebar.launch_args, str(tmp_path), '/tmp/proj/.ccb/ccbd/ccbd.sock', 'main'),
    ]
    assert pane_options['%1']['@ccb_sidebar_helper_id'] == 'sha256:new'


def test_current_sidebar_helper_uses_startup_snapshot_without_tmux_reads(monkeypatch, tmp_path: Path) -> None:
    controller = SimpleNamespace(_project_id='project-1', _layout=SimpleNamespace(project_root=tmp_path))
    sidebar = SimpleNamespace(launch_args=('ccb-agent-sidebar', '--pane-window', 'main'))
    topology_plan = SimpleNamespace(windows=(SimpleNamespace(name='main', sidebar=sidebar),))
    record = ProjectNamespacePaneRecord(
        pane_id='%1',
        session_name='ccb-project',
        window_name='main',
        role='sidebar',
        slot_key='sidebar:main',
        ccb_window='main',
        sidebar_instance='main',
        sidebar_helper_id='sha256:current',
        project_id='project-1',
        managed_by='ccbd',
        namespace_epoch=7,
        alive=True,
    )
    monkeypatch.setattr(materialize_topology, 'sidebar_helper_fingerprint', lambda: 'sha256:current')

    refreshed = materialize_topology.refresh_topology_sidebar_helpers(
        controller,
        object(),
        topology_plan=topology_plan,
        pane_records={'%1': record},
        tmux_session_name='ccb-project',
        namespace_epoch=7,
    )

    assert refreshed == ()


def test_sidebar_launch_plan_matches_fingerprint_to_resolved_runtime(tmp_path: Path, monkeypatch) -> None:
    helper = tmp_path / 'ccb-agent-sidebar'
    helper.write_bytes(b'helper-v1')
    helper.chmod(0o755)
    monkeypatch.setenv(SIDEBAR_ENV_PATH, str(helper))

    args, identity = materialize_topology.sidebar_launch_plan(
        ('ccb-agent-sidebar', '--pane-window', 'main'),
        env=dict(os.environ),
        which=lambda name: None,
        script_root=tmp_path / 'repo',
    )

    assert args == (str(helper), '--pane-window', 'main')
    assert identity == f'sha256:{hashlib.sha256(b"helper-v1").hexdigest()}'

    helper.write_bytes(b'helper-v2')
    _args, changed_identity = materialize_topology.sidebar_launch_plan(
        ('ccb-agent-sidebar', '--pane-window', 'main'),
        env=dict(os.environ),
        which=lambda name: None,
        script_root=tmp_path / 'repo',
    )

    assert changed_identity == f'sha256:{hashlib.sha256(b"helper-v2").hexdigest()}'
    assert changed_identity != identity


def test_sidebar_launch_plan_missing_helper_yields_placeholder_without_identity(tmp_path: Path) -> None:
    args, identity = materialize_topology.sidebar_launch_plan(
        ('ccb-agent-sidebar', '--pane-window', 'main'),
        env={},
        which=lambda name: None,
        script_root=tmp_path / 'repo',
    )

    assert args[:2] == ('sh', '-lc')
    assert identity is None


class _SidebarStubBackend:
    def __init__(self, pane_width: int = 0) -> None:
        self.pane_width = pane_width
        self.split_calls: list[tuple[str, str, int]] = []
        self.respawn_cmds: list[tuple[str, str]] = []
        self.pane_options: dict[str, dict[str, str]] = {}
        self.counter = 0

    def _tmux_run(self, args, *, check=False, capture=False, timeout=None):
        del check, capture, timeout
        if args[:4] == ['display-message', '-p', '-t', '%1']:
            return SimpleNamespace(returncode=0, stdout=f'{self.pane_width}\n', stderr='')
        raise AssertionError(f'unexpected tmux command: {args}')

    def split_pane(self, target, *, direction, percent, cmd=None, cwd=None):
        del cmd, cwd
        self.counter += 1
        pane_id = f'%{self.counter + 1}'
        self.split_calls.append((target, direction, percent))
        return pane_id

    def respawn_pane(self, pane_id, *, cmd, cwd=None, remain_on_exit=True):
        del cwd, remain_on_exit
        self.respawn_cmds.append((pane_id, cmd))

    def set_pane_title(self, pane_id, title):
        self.pane_options.setdefault(pane_id, {})['pane_title'] = title

    def set_pane_user_option(self, pane_id, name, value):
        self.pane_options.setdefault(pane_id, {})[name] = value


def _sidebar_window(position: str, width: object) -> SimpleNamespace:
    return SimpleNamespace(
        name='main',
        sidebar=SimpleNamespace(
            mode='every_window',
            width=width,
            bottom_height=20,
            position=position,
            launch_args=(
                'ccb-agent-sidebar',
                '--ccbd-socket',
                '/tmp/ccbd.sock',
                '--project-root',
                '/repo',
                '--pane-window',
                'main',
            ),
        ),
    )


def test_create_window_sidebar_left_keeps_root_and_splits_user_pane(
    tmp_path: Path,
    monkeypatch,
) -> None:
    monkeypatch.delenv('CCB_TMUX_THEME_PROFILE', raising=False)
    helper = tmp_path / 'ccb-agent-sidebar'
    helper.write_bytes(b'sidebar-helper')
    helper.chmod(0o755)
    monkeypatch.setenv(SIDEBAR_ENV_PATH, str(helper))
    backend = _SidebarStubBackend()
    controller = SimpleNamespace(_project_id='project-1', _layout=SimpleNamespace(project_root=tmp_path))

    user_root, sidebar_pane = materialize_topology.create_window_sidebar(
        controller,
        backend,
        window=_sidebar_window('left', '15%'),
        root_pane='%1',
        namespace_epoch=3,
    )

    assert (user_root, sidebar_pane) == ('%2', '%1')
    assert backend.split_calls == [('%1', 'right', 85)]
    assert len(backend.respawn_cmds) == 1
    assert backend.respawn_cmds[0][0] == '%1'
    command = backend.respawn_cmds[0][1]
    assert command.startswith('CCB_SIDEBAR_THEME_PROFILE=')
    assert str(helper) in command
    options = backend.pane_options['%1']
    assert options['@ccb_role'] == 'sidebar'
    assert options['@ccb_slot'] == 'sidebar:main'
    assert options['@ccb_window'] == 'main'
    assert options['@ccb_sidebar_instance'] == 'main'
    assert options['@ccb_namespace_epoch'] == '3'
    assert options['@ccb_managed_by'] == 'ccbd'
    assert options[materialize_topology.SIDEBAR_HELPER_ID_OPTION] == (
        f'sha256:{hashlib.sha256(b"sidebar-helper").hexdigest()}'
    )


def test_create_window_sidebar_right_splits_sidebar_pane_with_cell_width(
    tmp_path: Path,
    monkeypatch,
) -> None:
    monkeypatch.delenv('CCB_TMUX_THEME_PROFILE', raising=False)
    helper = tmp_path / 'ccb-agent-sidebar'
    helper.write_bytes(b'sidebar-helper')
    helper.chmod(0o755)
    monkeypatch.setenv(SIDEBAR_ENV_PATH, str(helper))
    backend = _SidebarStubBackend(pane_width=100)
    controller = SimpleNamespace(_project_id='project-1', _layout=SimpleNamespace(project_root=tmp_path))

    user_root, sidebar_pane = materialize_topology.create_window_sidebar(
        controller,
        backend,
        window=_sidebar_window('right', 30),
        root_pane='%1',
        namespace_epoch=3,
    )

    assert (user_root, sidebar_pane) == ('%1', '%2')
    assert backend.split_calls == [('%1', 'right', 30)]
    assert str(helper) in backend.respawn_cmds[0][1]
    assert backend.respawn_cmds[0][0] == '%2'
    options = backend.pane_options['%2']
    assert options['@ccb_role'] == 'sidebar'
    assert options['@ccb_sidebar_instance'] == 'main'
    assert options[materialize_topology.SIDEBAR_HELPER_ID_OPTION] == (
        f'sha256:{hashlib.sha256(b"sidebar-helper").hexdigest()}'
    )


def test_complete_sidebar_launch_args_fills_missing_required_flags() -> None:
    # Regression shape of the live incident: the plan argv reached respawn as
    # `ccb-agent-sidebar --pane-window main` (no --ccbd-socket/--project-root),
    # which exits status 2 "missing required argument" and leaves a dead pane.
    args = complete_sidebar_launch_args(
        ('ccb-agent-sidebar', '--pane-window', 'main'),
        ccbd_socket_path='/proj/.ccb/ccbd/ccbd.sock',
        project_root='/proj',
        pane_window='main',
    )

    assert args == (
        'ccb-agent-sidebar',
        '--pane-window',
        'main',
        '--ccbd-socket',
        '/proj/.ccb/ccbd/ccbd.sock',
        '--project-root',
        '/proj',
    )


def test_complete_sidebar_launch_args_builds_canonical_argv_from_empty_plan() -> None:
    args = complete_sidebar_launch_args(
        (),
        ccbd_socket_path='/proj/.ccb/ccbd/ccbd.sock',
        project_root='/proj',
        pane_window='main',
    )

    assert args == (
        'ccb-agent-sidebar',
        '--ccbd-socket',
        '/proj/.ccb/ccbd/ccbd.sock',
        '--project-root',
        '/proj',
        '--pane-window',
        'main',
    )


def test_complete_sidebar_launch_args_returns_none_without_context_value() -> None:
    assert (
        complete_sidebar_launch_args(
            ('ccb-agent-sidebar', '--pane-window', 'main'),
            project_root='/proj',
            pane_window='main',
        )
        is None
    )
    assert complete_sidebar_launch_args((), project_root='/proj') is None


def test_complete_sidebar_launch_args_keeps_custom_binary_argv() -> None:
    args = ('/opt/bin/ccb-agent-sidebar', '--ccbd-socket', 's', '--project-root', 'r', '--pane-window', 'w')

    assert complete_sidebar_launch_args(args) == args


def test_respawn_sidebar_completes_deficient_plan_argv(tmp_path: Path, monkeypatch) -> None:
    helper = tmp_path / 'ccb-agent-sidebar'
    helper.write_bytes(b'sidebar-helper')
    helper.chmod(0o755)
    monkeypatch.setenv(SIDEBAR_ENV_PATH, str(helper))
    monkeypatch.setattr(materialize_topology, 'tmux_theme_profile', lambda: 'default')
    respawns: list[tuple[str, str]] = []
    monkeypatch.setattr(
        materialize_topology,
        'respawn_pane',
        lambda _backend, *, pane_id, command, cwd, timeout_s=None: respawns.append(
            (pane_id, command)
        ),
    )

    materialize_topology._respawn_sidebar(
        object(),
        '%0',
        ('ccb-agent-sidebar', '--pane-window', 'main'),
        cwd=str(tmp_path / 'proj'),
        ccbd_socket_path=str(tmp_path / 'proj' / '.ccb' / 'ccbd' / 'ccbd.sock'),
        pane_window='main',
    )

    pane_id, command = respawns[0]
    assert pane_id == '%0'
    assert str(helper) in command
    assert f'--ccbd-socket {tmp_path / "proj" / ".ccb" / "ccbd" / "ccbd.sock"}' in command
    assert f'--project-root {tmp_path / "proj"}' in command
    assert '--pane-window main' in command


def test_respawn_sidebar_never_launches_helper_from_empty_argv_without_socket(
    tmp_path: Path,
    monkeypatch,
) -> None:
    monkeypatch.setattr(materialize_topology, 'tmux_theme_profile', lambda: 'default')
    respawns: list[tuple[str, str]] = []
    monkeypatch.setattr(
        materialize_topology,
        'respawn_pane',
        lambda _backend, *, pane_id, command, cwd, timeout_s=None: respawns.append(
            (pane_id, command)
        ),
    )

    materialize_topology._respawn_sidebar(
        object(),
        '%0',
        (),
        cwd=str(tmp_path / 'proj'),
        pane_window='main',
    )

    _pane_id, command = respawns[0]
    assert 'CCB sidebar helper unavailable' in command
    assert str(tmp_path / 'ccb-agent-sidebar') not in command


def test_complete_sidebar_launch_args_completes_custom_sidebar_path_missing_flags() -> None:
    args = complete_sidebar_launch_args(
        ('/opt/bin/ccb-agent-sidebar', '--pane-window', 'main'),
        ccbd_socket_path='/proj/.ccb/ccbd/ccbd.sock',
        project_root='/proj',
        pane_window='main',
    )

    assert args == (
        '/opt/bin/ccb-agent-sidebar',
        '--pane-window',
        'main',
        '--ccbd-socket',
        '/proj/.ccb/ccbd/ccbd.sock',
        '--project-root',
        '/proj',
    )


def test_complete_sidebar_launch_args_passes_through_non_sidebar_command() -> None:
    args = ('htop', '--some-flag')

    assert complete_sidebar_launch_args(args) == args


def test_create_window_sidebar_records_identity_from_executed_helper(
    tmp_path: Path,
    monkeypatch,
) -> None:
    monkeypatch.delenv('CCB_TMUX_THEME_PROFILE', raising=False)
    helper = tmp_path / 'ccb-agent-sidebar'
    helper.write_bytes(b'sidebar-helper')
    helper.chmod(0o755)
    monkeypatch.setenv(SIDEBAR_ENV_PATH, str(helper))
    backend = _SidebarStubBackend()
    controller = SimpleNamespace(
        _project_id='project-1',
        _layout=SimpleNamespace(
            project_root=tmp_path,
            ccbd_socket_path=str(tmp_path / '.ccb' / 'ccbd' / 'ccbd.sock'),
        ),
    )
    window = SimpleNamespace(
        name='main',
        sidebar=SimpleNamespace(
            mode='every_window',
            width='15%',
            bottom_height=20,
            position='left',
            launch_args=(),
        ),
    )

    user_root, sidebar_pane = materialize_topology.create_window_sidebar(
        controller,
        backend,
        window=window,
        root_pane='%1',
        namespace_epoch=3,
    )

    assert (user_root, sidebar_pane) == ('%2', '%1')
    command = backend.respawn_cmds[0][1]
    assert str(helper) in command
    assert f'--ccbd-socket {tmp_path / ".ccb" / "ccbd" / "ccbd.sock"}' in command
    assert '--pane-window main' in command
    assert backend.pane_options['%1'][materialize_topology.SIDEBAR_HELPER_ID_OPTION] == (
        f'sha256:{hashlib.sha256(b"sidebar-helper").hexdigest()}'
    )


def test_create_window_sidebar_spawns_placeholder_without_recording_identity(
    tmp_path: Path,
    monkeypatch,
) -> None:
    # The launched pane is the visible placeholder, not the helper: recording a
    # helper identity here would make refresh treat the placeholder as current.
    monkeypatch.delenv('CCB_TMUX_THEME_PROFILE', raising=False)
    helper = tmp_path / 'ccb-agent-sidebar'
    helper.write_bytes(b'sidebar-helper')
    helper.chmod(0o755)
    monkeypatch.setenv(SIDEBAR_ENV_PATH, str(helper))
    backend = _SidebarStubBackend()
    controller = SimpleNamespace(
        _project_id='project-1',
        _layout=SimpleNamespace(project_root=tmp_path),
    )
    window = SimpleNamespace(
        name='main',
        sidebar=SimpleNamespace(
            mode='every_window',
            width='15%',
            bottom_height=20,
            position='left',
            launch_args=(),
        ),
    )

    materialize_topology.create_window_sidebar(
        controller,
        backend,
        window=window,
        root_pane='%1',
        namespace_epoch=3,
    )

    assert 'CCB sidebar helper unavailable' in backend.respawn_cmds[0][1]
    assert materialize_topology.SIDEBAR_HELPER_ID_OPTION not in backend.pane_options.get('%1', {})


def test_create_window_sidebar_completes_custom_sidebar_path_and_records_its_identity(
    tmp_path: Path,
    monkeypatch,
) -> None:
    monkeypatch.delenv('CCB_TMUX_THEME_PROFILE', raising=False)
    helper = tmp_path / 'opt' / 'bin' / 'ccb-agent-sidebar'
    helper.parent.mkdir(parents=True)
    helper.write_bytes(b'custom-sidebar-helper')
    helper.chmod(0o755)
    monkeypatch.delenv(SIDEBAR_ENV_PATH, raising=False)
    backend = _SidebarStubBackend()
    controller = SimpleNamespace(
        _project_id='project-1',
        _layout=SimpleNamespace(
            project_root=tmp_path,
            ccbd_socket_path=str(tmp_path / '.ccb' / 'ccbd' / 'ccbd.sock'),
        ),
    )
    window = SimpleNamespace(
        name='main',
        sidebar=SimpleNamespace(
            mode='every_window',
            width='15%',
            bottom_height=20,
            position='left',
            launch_args=(str(helper), '--pane-window', 'main'),
        ),
    )

    materialize_topology.create_window_sidebar(
        controller,
        backend,
        window=window,
        root_pane='%1',
        namespace_epoch=3,
    )

    command = backend.respawn_cmds[0][1]
    assert str(helper) in command
    assert f'--ccbd-socket {tmp_path / ".ccb" / "ccbd" / "ccbd.sock"}' in command
    assert f'--project-root {tmp_path}' in command
    assert backend.pane_options['%1'][materialize_topology.SIDEBAR_HELPER_ID_OPTION] == (
        f'sha256:{hashlib.sha256(b"custom-sidebar-helper").hexdigest()}'
    )
