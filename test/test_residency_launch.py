"""Residency policy and worker launch: deterministic launch decisions only.

Linux only: residency workers are Linux tmux panes and the policy reports no
worker mode anywhere else.
"""
from __future__ import annotations

from dataclasses import replace
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import stat
import sys
import tempfile
from types import SimpleNamespace as NS

import pytest

from agents.models import (
    AgentSpec,
    PermissionMode,
    QueuePolicy,
    RestoreMode,
    RuntimeMode,
    WorkspaceMode,
)
import cli.services.runtime_launch_runtime.tmux_runtime as tmux_runtime
from provider_backends.omp.worker import signature as omp_signature
from provider_backends.residency import implicit
from provider_backends.residency import launcher as residency
from provider_backends.residency import policy, supervisor, transport
from provider_core.contracts import ProviderRuntimeLauncher
from storage.path_helpers import UNIX_SOCKET_SAFE_BYTES, unix_socket_path_is_safe
from storage.paths import PathLayout

pytestmark = pytest.mark.skipif(sys.platform != 'linux', reason='residency workers are Linux tmux only')

PROVIDER = 'claude'
LAUNCH = 'ccb-alpha-launch'
LEASE = {'record_type': 'ccbd_lease', 'ccbd_pid': 1, 'generation': 1, 'project_id': 'project-test',
         'mount_state': 'mounted'}

# The fallback names ``alpha`` / ``claude`` spell under a runtime root, each with its separator.
_READABLE_NAME = 1 + len('0123456789ab-alpha-claude.sock')
_DIGEST_NAME = 1 + len('w-0123456789abcdef.sock')


def _spec(name='alpha', provider=PROVIDER, env=None, **fields) -> AgentSpec:
    values = dict(
        name=name,
        provider=provider,
        target='.',
        workspace_mode=WorkspaceMode.GIT_WORKTREE,
        workspace_root=None,
        runtime_mode=RuntimeMode.PANE_BACKED,
        restore_default=RestoreMode.AUTO,
        permission_default=PermissionMode.MANUAL,
        queue_policy=QueuePolicy.SERIAL_PER_AGENT,
        env={'CCB_RESIDENCY': 'auto', **(env or {})},
    )
    return AgentSpec(**{**values, **fields})


def _residency(spec, value):
    return replace(spec, env={} if value is None else {**spec.env, 'CCB_RESIDENCY': value})


def _context(root: Path):
    paths = PathLayout(root)
    paths.ccbd_dir.mkdir(parents=True)
    paths.ccbd_lease_path.write_text(json.dumps(LEASE))
    return NS(paths=paths, project=NS(project_id='project-test', project_root=root))


@pytest.fixture(autouse=True)
def runtime_root(monkeypatch):
    """A short, private fallback socket root; never the user's real runtime directory."""
    root = Path(tempfile.mkdtemp(prefix='ccb-res-', dir='/tmp'))
    monkeypatch.setattr(residency, 'runtime_socket_root', lambda: root / 'rt')
    try:
        yield root / 'rt'
    finally:
        shutil.rmtree(root, ignore_errors=True)


@pytest.fixture
def context(tmp_path):
    return _context(tmp_path / 'project')


@pytest.fixture
def short_context():
    """A project root short enough to keep the control socket beside the guard."""
    root = Path(tempfile.mkdtemp(prefix='ccb-res-', dir='/tmp'))
    try:
        yield _context(root)
    finally:
        shutil.rmtree(root, ignore_errors=True)


def _guard(context, spec, **fields):
    path = context.paths.agent_provider_state_dir(spec.name, spec.provider) / residency.MANAGED_GUARD
    path.parent.mkdir(parents=True, exist_ok=True)
    record = dict(version=1, actor=spec.name, project_id='project-test', phase='resident',
                  session_id=None, checkpoint=None, acked=[])
    record.update(fields)
    path.write_text(json.dumps(record))
    return path


class _Driver:
    """Stands in for a verified driver: records argv and may refuse one option."""

    def __init__(self, refused=None) -> None:
        self.refused = refused
        self.argv = []

    def validate(self, argv) -> None:
        self.argv.append(list(argv))
        if self.refused in argv:
            raise ValueError('fake option refused')


def _standard_launcher(template, *, provider=PROVIDER, post_launch=None, seen=None,
                       payload_builder=None):
    def build_start_cmd(command, spec, runtime_dir, launch_session_id, *, prepared_state=None):
        if seen is not None:
            seen.append('build_start_cmd')
        return template

    def build_session_payload(context, spec, plan, runtime_dir, run_cwd, pane_id, pane_title_marker,
                              start_cmd, launch_session_id, prepared_state):
        if payload_builder is not None:
            return payload_builder(spec)
        return {'provider': spec.provider, 'start_cmd': start_cmd, 'work_dir': str(run_cwd)}

    return ProviderRuntimeLauncher(
        provider=provider,
        launch_mode='simple_tmux',
        prepare_launch_context=lambda context, spec, plan, runtime_dir, prepared_state: prepared_state,
        build_start_cmd=build_start_cmd,
        build_session_payload=build_session_payload,
        post_launch=post_launch,
    )


def _launch(context, template, spec=None, *, driver=None, command=None, prepared=None, post_launch=None,
            launcher=None):
    """Run one wrapped launch: returns ``(start_cmd, session payload, prepared_state)``."""
    spec = spec or _spec()
    driver = driver or _Driver()
    original = policy.driver
    policy.driver = lambda provider: driver
    try:
        wrapped = residency.wrap_runtime_launcher(
            launcher or _standard_launcher(template, provider=spec.provider, post_launch=post_launch),
            context=context, spec=spec,
        )
        prepared = {'run_cwd': str(context.project.project_root), **(prepared or {})}
        command = command or NS(restore=True, auto_permission=False, reset_context=False)
        cmd = wrapped.build_start_cmd(command, spec, context.paths.ccbd_dir / 'rt', LAUNCH, prepared_state=prepared)
        payload = wrapped.build_session_payload(
            context, spec, NS(workspace_path=context.project.project_root), context.paths.ccbd_dir / 'rt',
            Path(prepared['run_cwd']), '%1', 'CCB-alpha', cmd, LAUNCH, prepared,
        )
        if wrapped.post_launch is not None:
            wrapped.post_launch(object(), '%1', context.paths.ccbd_dir / 'rt', LAUNCH, prepared)
        return cmd, payload, prepared
    finally:
        policy.driver = original


def _worker(context, cmd, *, stdin_null=True):
    """``(prefix, python argv, options)`` of a worker start command."""
    assert cmd.endswith(' < /dev/null') is stdin_null
    prefix, _, tail = cmd.rpartition('; exec ')
    argv = shlex.split(tail.removesuffix(' < /dev/null'))
    assert argv[1:4] == ['-I', str(Path(supervisor.__file__).resolve()), str(context.paths.ccbd_lease_path)]
    return prefix, argv, json.loads(argv[5])


def _deep_runtime_root(runtime_root: Path, directory_bytes: int, monkeypatch) -> Path:
    """Point the fallback at a root whose private worker directory spells exactly ``directory_bytes``."""
    padding = directory_bytes - len(f'ccb-worker-{os.getuid()}') - 2 - len(str(runtime_root))
    assert padding >= 1, 'the fixture root leaves no room for this case'
    root = runtime_root / ('d' * padding)
    monkeypatch.setattr(residency, 'runtime_socket_root', lambda: root)
    return root / f'ccb-worker-{os.getuid()}'


# -- policy -------------------------------------------------------------------


@pytest.mark.parametrize('value,expected', [
    (None, None), ('', None), ('   ', None), ('always', 'always'), ('auto', 'auto'), (' Auto ', 'auto'),
    ('ONDEMAND', 'ondemand'),
])
def test_residency_is_opt_in_and_normalized(value, expected):
    assert policy.requested(_residency(_spec(), value)) == expected


def test_unrequested_and_explicit_always_are_ordinary():
    assert policy.mode(_residency(_spec(), None)) == 'always'
    assert policy.reason(_residency(_spec(), None)) == 'not_requested'
    assert policy.mode(_residency(_spec(), 'always')) == 'always'
    assert policy.reason(_residency(_spec(), 'always')) == 'always'
    assert policy.reason(_residency(_spec(), 'auto')) == ''
    assert policy.mode(_residency(_spec(), 'ondemand')) == 'ondemand'


@pytest.mark.parametrize('value', ['bogus', '1', 'yes', 'resident'])
def test_invalid_residency_mode_is_a_configuration_error(value):
    spec = _residency(_spec(), value)
    for decide in (policy.requested, policy.mode, policy.reason):
        with pytest.raises(ValueError, match='CCB_RESIDENCY'):
            decide(spec)


def test_environment_outside_the_spec_cannot_request_a_worker(monkeypatch):
    monkeypatch.setenv('CCB_RESIDENCY', 'auto')
    assert policy.mode(_residency(_spec(), None)) == 'always'


def test_unsupported_provider_stays_ordinary_and_reports_its_blocker(monkeypatch):
    monkeypatch.setitem(policy.availability.BLOCKERS, 'blockedprov', 'no_durable_resume')
    blocked = _spec(provider='blockedprov')
    assert policy.supported('blockedprov') is False
    assert policy.mode(blocked) == 'always'
    assert policy.reason(blocked) == policy.blocker('blockedprov') == 'no_durable_resume'
    unlisted = _spec(provider='unlistedprov')
    assert policy.supported('unlistedprov') is False
    assert policy.reason(unlisted) == policy.blocker('unlistedprov') == policy.UNVERIFIED_PROVIDER
    assert policy.supported(PROVIDER) is True


@pytest.mark.parametrize('fields,reason', [
    (dict(name='frontdesk'), 'frontdesk_protected'),
    (dict(role='ccb.frontdesk'), 'frontdesk_protected'),
    (dict(role='agentroles.ccb_frontdesk'), 'frontdesk_protected'),
    (dict(runtime_mode=RuntimeMode.HEADLESS), 'external_runtime'),
    (dict(runtime_mode=RuntimeMode.PTY_BACKED), 'external_runtime'),
    (dict(dispatch_disabled=True), 'interactive_agent'),
])
def test_protected_agents_never_become_workers(fields, reason):
    spec = _spec(**fields)
    assert policy.mode(spec) == 'always'
    assert policy.reason(spec) == reason


def test_protection_outranks_an_unsupported_provider(monkeypatch):
    monkeypatch.setitem(policy.availability.BLOCKERS, 'blockedprov', 'no_durable_resume')
    assert policy.reason(_spec(name='frontdesk', provider='blockedprov')) == 'frontdesk_protected'


def test_hosts_without_linux_tmux_workers_stay_ordinary(monkeypatch):
    monkeypatch.setattr(policy.sys, 'platform', 'darwin')
    assert policy.mode(_spec()) == 'always'
    assert policy.reason(_spec()) == 'platform_unsupported'


def test_omp_follows_the_same_policy_and_keeps_its_m5_worker():
    legacy = _residency(_spec(provider='omp'), None)
    assert policy.supported('omp') is False and policy.blocker('omp') == 'omp_m5_worker_only'
    assert policy.mode(replace(legacy, env={'CCB_OMP_WORKER': '1'})) == 'auto'
    assert policy.mode(replace(legacy, env={'CCB_OMP_WORKER': 'true'})) == 'always'
    assert policy.reason(legacy) == 'not_requested'
    for value, expected in (('auto', 'auto'), ('ondemand', 'ondemand'), ('always', 'always')):
        spec = _spec(provider='omp', env={'CCB_RESIDENCY': value, 'CCB_OMP_WORKER': '1'})
        assert policy.mode(spec) == expected
        assert policy.reason(spec) == ('' if expected != 'always' else 'always')


@pytest.mark.parametrize('fields,reason', [
    (dict(name='frontdesk'), 'frontdesk_protected'),
    (dict(role='ccb.frontdesk'), 'frontdesk_protected'),
    (dict(role='agentroles.ccb_frontdesk'), 'frontdesk_protected'),
    (dict(runtime_mode=RuntimeMode.HEADLESS), 'external_runtime'),
    (dict(dispatch_disabled=True), 'interactive_agent'),
])
def test_omp_opt_in_respects_protections_like_every_other_provider(fields, reason):
    """An explicit or legacy OMP worker is reported only for an Agent that may run one."""
    for spec in (_spec(provider='omp', env={'CCB_RESIDENCY': 'auto'}, **fields),
                 _spec(provider='omp', env={'CCB_RESIDENCY': 'ondemand'}, **fields),
                 replace(_spec(provider='omp', **fields), env={'CCB_OMP_WORKER': '1'})):
        assert policy.mode(spec) == 'always'
        assert policy.reason(spec) == reason


def test_omp_opt_in_needs_linux_too(monkeypatch):
    monkeypatch.setattr(policy.sys, 'platform', 'darwin')
    for env in ({'CCB_RESIDENCY': 'auto'}, {'CCB_OMP_WORKER': '1'}):
        spec = _residency(_spec(provider='omp'), None)
        spec = replace(spec, env=env)
        assert policy.mode(spec) == 'always' and policy.reason(spec) == 'platform_unsupported'


def test_signature_matches_m5_and_follows_every_configuration_change():
    spec = _spec()
    assert policy.signature(spec) == omp_signature(spec)
    for changed in (replace(spec, env={**spec.env, 'OTHER': '1'}), replace(spec, model='opus'),
                    replace(spec, startup_args=('--x',)), replace(spec, description='d')):
        assert policy.signature(changed) != policy.signature(spec)


def test_driver_module_must_be_a_verified_worker_in_this_package(monkeypatch):
    driver = policy.driver(PROVIDER)
    assert callable(driver.Driver) and callable(driver.validate)
    monkeypatch.setitem(policy.availability.BLOCKERS, PROVIDER, 'withdrawn')
    with pytest.raises(ValueError, match='withdrawn'):
        policy.driver(PROVIDER)
    with pytest.raises(ValueError, match=policy.UNVERIFIED_PROVIDER):
        policy.driver('unlistedprov')


def test_allowlisted_drivers_are_supported_unless_blocked(monkeypatch):
    for name in policy.VERIFIED_DRIVERS:
        monkeypatch.delitem(policy.availability.BLOCKERS, name, raising=False)
        assert policy.supported(name) is True and callable(policy.driver(name).Driver)
    monkeypatch.setitem(policy.availability.BLOCKERS, 'codex', 'withdrawn')
    assert policy.supported('codex') is False and policy.blocker('codex') == 'withdrawn'


@pytest.mark.parametrize('name', ['supervisor', 'transport', 'policy', 'availability', 'launcher', '_acp',
                                  'bogus', 'claude.py', '../claude', ''])
def test_only_an_allowlisted_driver_name_is_supported(monkeypatch, name):
    """A module beside the supervisor, or any other name, is never a driver by itself."""
    monkeypatch.delitem(policy.availability.BLOCKERS, name, raising=False)
    assert policy.supported(name) is False
    assert policy.blocker(name) == policy.UNVERIFIED_PROVIDER
    with pytest.raises(ValueError, match=policy.UNVERIFIED_PROVIDER):
        policy.driver(name)


def test_cursor_waits_for_proof_and_reports_its_blocker(monkeypatch):
    assert 'cursor' not in policy.VERIFIED_DRIVERS
    monkeypatch.setitem(policy.availability.BLOCKERS, 'cursor', 'acp_lifecycle_unproven')
    spec = _spec(provider='cursor')
    assert policy.supported('cursor') is False
    assert policy.mode(spec) == 'always' and policy.reason(spec) == 'acp_lifecycle_unproven'


# -- worker launch ------------------------------------------------------------


def test_untouched_launchers(context):
    launcher = _standard_launcher('claude')
    assert residency.wrap_runtime_launcher(launcher, context=context, spec=_spec(provider='omp')) is launcher
    plain = NS()
    assert residency.wrap_runtime_launcher(plain, context=context, spec=_spec()) is plain


def test_launch_without_residency_keeps_the_provider_command_and_sidecar(context):
    cmd, payload, prepared = _launch(context, 'claude --continue', _residency(_spec(), None))
    assert cmd == 'claude --continue'
    assert not set(residency.SIDECAR_KEYS) & (payload.keys() | prepared.keys())
    assert residency.REASON_KEY not in payload


def test_worker_keeps_the_launch_environment_and_replaces_only_the_provider_command(short_context):
    context = short_context
    home = context.project.project_root / 'home'
    home.mkdir()
    state_dir = context.paths.agent_provider_state_dir('alpha', PROVIDER)
    environment = f'unset ANTHROPIC_API_KEY; export HOME={home} K=\'a b\' ANTHROPIC_API_KEY=sk-secret'
    cmd, payload, prepared = _launch(context, f'{environment}; claude --continue --settings \'{{"a": 1}}\'')
    prefix, argv, options = _worker(context, cmd)
    assert prefix == f'{environment}; export TMPDIR={state_dir}/tmp'
    assert stat.S_IMODE((state_dir / 'tmp').stat().st_mode) == 0o700
    assert argv[0] == os.path.realpath(sys.executable)
    assert argv[4] == policy.signature(_spec())
    assert options == {
        'provider': PROVIDER, 'actor': 'alpha', 'cwd': str(context.project.project_root.resolve()),
        'home': str(home), 'state_dir': str(state_dir), 'argv': ['claude'],
        'socket': str(state_dir / 'residency' / 'worker.sock'), 'launch': LAUNCH, 'mode': 'auto',
        'project_id': 'project-test',
    }
    assert 'sk-secret' not in argv[5]
    supervisor.options(argv[5])
    assert payload['start_cmd'] == cmd and payload['provider'] == PROVIDER
    for key, value in zip(residency.SIDECAR_KEYS, (options['socket'], argv[4], 'auto')):
        assert payload[key] == prepared[key] == value


def test_worker_passes_startup_arguments_through_the_driver(context):
    driver = _Driver()
    spec = replace(_spec(), startup_args=('--model', 'opus'))
    home = context.project.project_root / 'home'
    home.mkdir()
    template = f'export HOME={home}; claude'
    _, _, options = _worker(context, _launch(context, template, spec, driver=driver)[0])
    assert options['argv'] == ['claude', '--model', 'opus'] and options['mode'] == 'auto'
    assert driver.argv == [['claude', '--model', 'opus']]
    _, _, options = _worker(context, _launch(context, template, _residency(spec, 'ondemand'), driver=driver)[0])
    assert options['mode'] == 'ondemand'


def test_worker_owns_the_home_of_a_launcher_that_isolates_through_its_own_variable(context):
    home = context.paths.agent_provider_state_dir('alpha', 'codex') / 'home'
    home.mkdir(parents=True)
    cmd, _, _ = _launch(context, f'export CODEX_HOME={home} RUST_LOG=off; codex', _spec(provider='codex'))
    prefix, _, options = _worker(context, cmd)
    assert options['home'] == str(home)
    assert prefix == f'export CODEX_HOME={home} RUST_LOG=off; export HOME={home}; export TMPDIR={home.parent}/tmp'


def test_private_tmpdir_outside_the_worker_directories_is_replaced(context):
    state_dir = context.paths.agent_provider_state_dir('alpha', PROVIDER)
    home = state_dir / 'home'
    home.mkdir(parents=True)
    replaced, _, _ = _launch(context, f'export HOME={home} TMPDIR=/tmp; claude')
    assert f'; export TMPDIR={state_dir}/tmp; exec ' in replaced
    kept = f'export HOME={home} TMPDIR={home}/scratch'
    cmd, _, _ = _launch(context, f'{kept}; claude')
    assert cmd.startswith(kept + '; exec ') and 'TMPDIR' not in cmd[len(kept):]
    assert _worker(context, cmd)[2]['home'] == str(home)


def test_launcher_without_a_managed_home_cannot_start_a_worker(context):
    for template in ('claude', 'export HOME=relative/home; claude'):
        with pytest.raises(residency.Refused, match='home_unmanaged'):
            _launch(context, template)


def test_opencode_worker_reads_a_config_copy_that_asks_before_side_effects(context):
    state_dir = context.paths.agent_provider_state_dir('alpha', 'opencode')
    home = state_dir / 'home'
    home.mkdir(parents=True)
    generated = state_dir / 'opencode.json'
    original = {'$schema': 'https://opencode.ai/config.json', 'instructions': ['memory']}
    generated.write_text(json.dumps(original))
    cmd, _, _ = _launch(context, f'export HOME={home} OPENCODE_CONFIG={generated}; opencode',
                              _spec(provider='opencode'))
    _, _, options = _worker(context, cmd)
    copy = state_dir / 'residency' / 'opencode-config.json'
    assert options['home'] == str(home) and options['state_dir'] == str(state_dir)
    assert f'export OPENCODE_CONFIG={copy}' in cmd
    assert json.loads(copy.read_text()) == {
        **original,
        'agent': {'build': {'permission': {'*': 'ask', 'read': 'allow', 'glob': 'allow', 'grep': 'allow',
                                           'list': 'allow', 'todowrite': 'allow'}}},
    }
    assert stat.S_IMODE(copy.stat().st_mode) == 0o600
    assert json.loads(generated.read_text()) == original


def test_opencode_worker_keeps_a_pinned_profile_and_names_the_agent_it_runs(context):
    state_dir = context.paths.agent_provider_state_dir('alpha', 'opencode')
    home = state_dir / 'home'
    home.mkdir(parents=True)
    generated = state_dir / 'opencode.json'
    pinned = {'plan': {'permission': {'git status': 'allow', '*': 'ask'}}}
    generated.write_text(json.dumps({'agent': pinned}))
    spec = _spec(provider='opencode', startup_args=('--agent', 'plan'))
    template = f'export HOME={home} OPENCODE_CONFIG={generated}; opencode --agent plan'
    cmd, _, _ = _launch(context, template, spec)
    _, _, options = _worker(context, cmd)
    assert options['argv'] == ['opencode', '--agent', 'plan']
    assert json.loads((state_dir / 'residency' / 'opencode-config.json').read_text())['agent'] == pinned
    generated.write_text('{not json')
    with pytest.raises(residency.Refused, match='config_unreadable'):
        _launch(context, template, spec)


def test_socket_falls_back_to_a_private_runtime_directory_for_long_state_paths(runtime_root, tmp_path):
    root = tmp_path / ('x' * 90) / ('y' * 40)
    long_context = _context(root)
    home = root / 'home'
    home.mkdir()
    _, _, options = _worker(long_context, _launch(long_context, f'export HOME={home}; claude')[0])
    directory = runtime_root / f'ccb-worker-{os.getuid()}'
    assert options['socket'] == str(directory / f'{long_context.paths.project_socket_key}-alpha-{PROVIDER}.sock')
    assert stat.S_IMODE(directory.stat().st_mode) == 0o700
    transport.owner_directory(directory)
    transport.owner_directory(runtime_root)


def test_socket_falls_back_to_a_digest_name_when_no_readable_name_fits(runtime_root, tmp_path, monkeypatch):
    """A deeper runtime root leaves no room for ``<project>-<actor>-<provider>.sock``."""
    root = tmp_path / ('x' * 90) / ('y' * 40)
    long_context = _context(root)
    home = root / 'home'
    home.mkdir()
    directory = _deep_runtime_root(runtime_root, UNIX_SOCKET_SAFE_BYTES - _READABLE_NAME + 1, monkeypatch)
    template = f'export HOME={home}; claude'
    _, _, options = _worker(long_context, _launch(long_context, template)[0])
    socket = Path(options['socket'])
    readable = directory / f'{long_context.paths.project_socket_key}-alpha-{PROVIDER}.sock'
    assert socket.parent == directory and not unix_socket_path_is_safe(readable)
    assert re.fullmatch(r'w-[0-9a-f]{16}\.sock', socket.name) and unix_socket_path_is_safe(socket)
    assert stat.S_IMODE(directory.stat().st_mode) == 0o700
    transport.owner_directory(directory)
    _, _, again = _worker(long_context, _launch(long_context, template)[0])
    assert again['socket'] == options['socket']


@pytest.mark.parametrize('directory_bytes,kind', [
    (UNIX_SOCKET_SAFE_BYTES - _READABLE_NAME, 'readable'),    # the readable name ends exactly at the limit
    (UNIX_SOCKET_SAFE_BYTES - _READABLE_NAME + 1, 'digest'),  # one byte over it: the digest takes over
    (UNIX_SOCKET_SAFE_BYTES - _DIGEST_NAME, 'digest'),        # the digest ends exactly at the limit
    (UNIX_SOCKET_SAFE_BYTES - _DIGEST_NAME + 1, 'refused'),   # one byte over it: no name fits this root
])
def test_socket_name_follows_the_byte_limit_exactly(runtime_root, tmp_path, monkeypatch, directory_bytes, kind):
    directory = _deep_runtime_root(runtime_root, directory_bytes, monkeypatch)
    context = _context(tmp_path / 'project')
    state_dir = tmp_path / ('x' * 90) / ('y' * 40)  # beside the guard no socket path fits
    if kind == 'refused':
        with pytest.raises(residency.Refused) as refused:
            residency._socket(context, _spec(), state_dir)
        assert refused.value.reason == 'socket_path_too_long'
        return
    socket = residency._socket(context, _spec(), state_dir)
    assert socket.parent == directory and unix_socket_path_is_safe(socket)
    if kind == 'readable':
        assert socket.name == f'{context.paths.project_socket_key}-alpha-{PROVIDER}.sock'
    else:
        assert re.fullmatch(r'w-[0-9a-f]{16}\.sock', socket.name)


def test_digest_name_is_stable_and_distinct_per_project_actor_and_provider(runtime_root, tmp_path, monkeypatch):
    _deep_runtime_root(runtime_root, UNIX_SOCKET_SAFE_BYTES - _READABLE_NAME + 1, monkeypatch)
    state_dir = tmp_path / ('x' * 90) / ('y' * 40)  # beside the guard no socket path fits
    project, other = _context(tmp_path / 'one'), _context(tmp_path / 'two')

    def name(context, spec):
        return residency._socket(context, spec, state_dir).name

    assert name(project, _spec()) == name(project, _spec())
    assert len({name(project, _spec()), name(other, _spec()), name(project, _spec(name='beta')),
                name(project, _spec(provider='opencode'))}) == 4
    # A readable name knows a project by the first 12 id characters only; the digest knows the whole id.
    first = NS(paths=NS(project_id='a' * 64, project_socket_key='a' * 12))
    second = NS(paths=NS(project_id='a' * 12 + 'b' * 52, project_socket_key='a' * 12))
    assert name(first, _spec()) != name(second, _spec())


@pytest.mark.parametrize('hazard', ['group_writable', 'symlink'])
def test_digest_socket_keeps_the_directory_guards(runtime_root, tmp_path, monkeypatch, hazard):
    directory = _deep_runtime_root(runtime_root, UNIX_SOCKET_SAFE_BYTES - _DIGEST_NAME, monkeypatch)
    context = _context(tmp_path / 'project')
    state_dir = tmp_path / ('x' * 90) / ('y' * 40)  # beside the guard no socket path fits
    residency._socket(context, _spec(), state_dir)
    if hazard == 'group_writable':
        directory.chmod(0o770)
    else:
        elsewhere = tmp_path / 'elsewhere'
        elsewhere.mkdir()
        directory.rmdir()
        directory.symlink_to(elsewhere, target_is_directory=True)
    with pytest.raises(residency.Refused) as refused:
        residency._socket(context, _spec(), state_dir)
    assert refused.value.reason == 'worker_directory_unsafe'


def test_unsafe_socket_directory_refuses_the_worker(short_context):
    context = short_context
    state_dir = context.paths.agent_provider_state_dir('alpha', PROVIDER)
    (state_dir / 'residency').mkdir(parents=True)
    (state_dir / 'residency').chmod(0o770)
    home = context.project.project_root / 'home'
    home.mkdir()
    with pytest.raises(residency.Refused) as refused:
        _launch(context, f'export HOME={home}; claude')
    assert refused.value.reason == 'worker_directory_unsafe'


@pytest.mark.parametrize('template', [
    'sudo claude', 'claude; rm -rf /', 'claude "$HOME"', "claude 'unbalanced", 'export A; claude',
    'env X=1 claude',
])
def test_worker_needs_the_plain_provider_invocation(context, template):
    home = context.project.project_root / 'home'
    home.mkdir()
    with pytest.raises(residency.Refused) as refused:
        _launch(context, f'export HOME={home}; {template}')
    assert refused.value.reason == 'command_shape_unsupported'


@pytest.mark.parametrize('kind,reason', [
    ('template', 'command_template_unsupported'),
    ('reset', 'reset_context_unsupported'),
    ('start_override', 'start_command_override'),
    ('driver', 'driver_argv_rejected'),
])
def test_overrides_of_an_interactive_pane_are_refused_never_dropped(context, monkeypatch, kind, reason):
    home = context.project.project_root / 'home'
    home.mkdir()
    spec, command, driver = _spec(), None, None
    if kind == 'template':
        spec = replace(spec, provider_command_template='docker run {command}')
    elif kind == 'reset':
        command = NS(reset_context=True)
    elif kind == 'start_override':
        monkeypatch.setenv('CLAUDE_START_CMD', 'claude --dangerously-bypass-approvals')
    else:
        refused = '--dangerously-bypass-approvals'
        spec, driver = replace(spec, startup_args=(refused,)), _Driver(refused=refused)
    with pytest.raises(residency.Refused) as refused_error:
        _launch(context, f'export HOME={home}; claude', spec, command=command, driver=driver)
    assert refused_error.value.reason == reason


def _plain(**fields) -> AgentSpec:
    """An ordinary Agent without CCB_RESIDENCY, carrying the given launch flags."""
    return replace(_residency(_spec(), None), **fields)


def test_implicit_default_needs_no_residency_key_and_changes_no_policy():
    spec = _residency(_spec(), None)
    for value in (None, 'always', 'auto', 'ondemand'):
        other = replace(spec, env={} if value is None else {'CCB_RESIDENCY': value})
        assert implicit.can_default(other) is True
        assert policy.mode(other) == (policy.ALWAYS if value in (None, 'always') else value)
    assert implicit.can_default(_plain(startup_args=('--model', 'opus'))) is True


@pytest.mark.parametrize('fields', [
    dict(provider_command_template='docker run {command}'),
    dict(startup_args=('-p',)),
    dict(startup_args=('do something',)),
    dict(provider='gemini', startup_args=()),
])
def test_implicit_default_is_dropped_for_an_unsupported_launch(monkeypatch, fields):
    monkeypatch.delenv('CLAUDE_START_CMD', raising=False)
    assert implicit.can_default(_plain(**fields)) is False


@pytest.mark.parametrize('value,expected', [
    ('claude --dangerously-bypass-approvals', False), ('claude', False), ('  \t', True),
])
def test_implicit_default_is_dropped_for_a_start_command_override(monkeypatch, value, expected):
    monkeypatch.setenv('CLAUDE_START_CMD', value)
    monkeypatch.setenv('CODEX_START_CMD', 'codex --yolo')
    assert implicit.can_default(_plain()) is expected


@pytest.mark.parametrize('override,args,expected', [
    ('', (), True), ('omp', (), True), ('omp --mode collab', (), False), ('', ('--mode', 'x'), False),
    ('', ('--session-dir=/x',), False), ('', ('-p',), False), ('', ('--',), False), ('', ('--model', 'x'), True),
])
def test_implicit_default_honours_the_omp_worker_flags(monkeypatch, override, args, expected):
    monkeypatch.setattr(policy.sys, 'platform', 'linux')
    monkeypatch.setenv('OMP_START_CMD', override)
    assert implicit.can_default(_plain(provider='omp', startup_args=args)) is expected


def _implicit(**fields) -> AgentSpec:
    """The Agent as the loader hands it over under the project's implicit ``auto``: the mode is inherited, not written."""
    return replace(_residency(_spec(), None), env={'CCB_RESIDENCY': 'auto'}, inherited_env_keys=('CCB_RESIDENCY',),
                   implicit_residency=True, **fields)


def test_implicit_auto_worker_opens_no_native_session_at_launch(short_context):
    context = short_context
    home = context.project.project_root / 'home'
    home.mkdir()
    template = f'export HOME={home}; claude'
    cmd, payload, prepared = _launch(context, template, _implicit())
    _, argv, options = _worker(context, cmd)
    explicit = _worker(context, _launch(context, template)[0])[2]
    assert options == {**explicit, 'cold_if_unbound': True} and options['mode'] == 'auto'
    # Private to the launch: the signature, the mode and the sidecar are those of the explicit auto worker.
    assert argv[4] == policy.signature(_spec())
    assert payload['ccb_worker_mode'] == prepared['ccb_worker_mode'] == 'auto'
    assert supervisor.COLD_IF_UNBOUND not in payload and supervisor.COLD_IF_UNBOUND not in prepared
    assert not (Path(options['state_dir']) / residency.MANAGED_GUARD).exists()  # the supervisor alone writes it


@pytest.mark.parametrize('kind, mode', [
    ('explicit', 'auto'), ('explicit', 'ondemand'), ('implicit', 'ondemand'),  # a project defaulting to ondemand
])
def test_no_launch_but_the_implicit_auto_worker_asks_to_stay_cold(context, kind, mode):
    home = context.project.project_root / 'home'
    home.mkdir()
    spec = _spec(env={'CCB_RESIDENCY': mode}) if kind == 'explicit' else replace(_implicit(), env={'CCB_RESIDENCY': mode})
    _, _, options = _worker(context, _launch(context, f'export HOME={home}; claude', spec)[0])
    assert supervisor.COLD_IF_UNBOUND not in options and options['mode'] == mode


def test_bound_history_changes_nothing_in_the_launch_of_an_implicit_auto_worker(short_context):
    """Whether a native session is bound is read from the guard by the supervisor, never decided by the launch."""
    context = short_context
    home = context.project.project_root / 'home'
    home.mkdir()
    template = f'export HOME={home}; claude'
    plain = _worker(context, _launch(context, template, _implicit())[0])[2]
    for fields in (dict(session_id='native-session', phase='hibernated'), dict(phase='opening')):
        _guard(context, _spec(), **fields)
        assert _worker(context, _launch(context, template, _implicit())[0])[2] == plain

def test_worker_requires_the_lease_of_this_project(context):
    home = context.project.project_root / 'home'
    home.mkdir()
    context.paths.ccbd_lease_path.unlink()
    with pytest.raises(residency.Refused, match='lease_unavailable'):
        _launch(context, f'export HOME={home}; claude')
    context.paths.ccbd_lease_path.write_text(json.dumps({**LEASE, 'project_id': 'other'}))
    with pytest.raises(residency.Refused, match='lease_project_mismatch'):
        _launch(context, f'export HOME={home}; claude')


@pytest.mark.parametrize('fields,reason', [
    ({'actor': 'beta'}, 'guard_identity_mismatch'),
    ({'project_id': 'other'}, 'guard_identity_mismatch'),
    ({'version': 2}, 'guard_invalid'),
    ({'phase': 'closed'}, 'guard_invalid'),
    ({'session_id': ' session '}, 'guard_invalid'),
])
def test_untrusted_or_foreign_guard_refuses_every_launch(context, fields, reason):
    home = context.project.project_root / 'home'
    home.mkdir()
    path = _guard(context, _spec(), **fields)
    for spec in (_spec(), _residency(_spec(), None)):
        with pytest.raises(residency.Refused) as refused:
            _launch(context, f'export HOME={home}; claude', spec)
        assert refused.value.reason == reason
        if reason == 'guard_identity_mismatch':
            assert 'another Agent or project' in str(refused.value) and 'new Agent' in str(refused.value)
        assert path.exists()
    path.write_text('{not json')
    with pytest.raises(residency.Refused, match='guard_invalid'):
        _launch(context, f'export HOME={home}; claude', _residency(_spec(), None))


def test_managed_history_refuses_an_ordinary_pane_but_not_a_worker(context):
    home = context.project.project_root / 'home'
    home.mkdir()
    template = f'export HOME={home}; claude'
    _guard(context, _spec(), session_id='native-session', phase='hibernated')
    with pytest.raises(residency.Refused) as refused:
        _launch(context, template, _residency(_spec(), None))
    assert refused.value.reason == 'managed_history_guarded'
    guidance = str(refused.value).partition('(')[2]
    assert 'restore CCB_RESIDENCY auto or ondemand' in guidance and 'new Agent' in guidance
    assert 'clear' not in guidance
    _, payload, _ = _launch(context, template)
    assert payload['ccb_worker_mode'] == 'auto'
    _guard(context, _spec(), phase='opening')
    assert _launch(context, template, _residency(_spec(), None))[0] == template


@pytest.mark.parametrize('spec,prepared,reason', [
    (_spec(name='frontdesk'), {}, 'frontdesk_protected'),
    (_spec(provider='blockedprov'), {}, 'no_durable_resume'),
    (_spec(), {'ccb_backend_impl': 'herdr'}, 'backend_unsupported'),
])
def test_launch_that_cannot_be_a_worker_stays_ordinary_and_records_why(context, monkeypatch, spec, prepared, reason):
    monkeypatch.setitem(policy.availability.BLOCKERS, 'blockedprov', 'no_durable_resume')
    cmd, payload, state = _launch(context, 'provider --tui', spec, prepared=prepared)
    assert cmd == 'provider --tui'
    assert not set(residency.SIDECAR_KEYS) & payload.keys()
    assert payload[residency.REASON_KEY] == state[residency.REASON_KEY] == reason


def test_split_command_keeps_quoted_values_and_last_assignment_wins():
    command = 'export A=1 B="x y"; unset A; export B=z C="${KEEP}";\nprovider --flag \'a;b\''
    exports, prefix, tail = residency.split_command(command, ['provider'])
    assert exports == {'B': 'z', 'C': '${KEEP}'}
    assert prefix == 'export A=1 B="x y"; unset A; export B=z C="${KEEP}"'
    assert tail == 'provider --flag \'a;b\''
    assert residency.split_command('provider', ['provider']) == ({}, '', 'provider')


def test_post_launch_hook_of_an_interactive_pane_is_skipped_for_a_worker(context):
    home = context.project.project_root / 'home'
    home.mkdir()
    seen = []
    _launch(context, f'export HOME={home}; claude', post_launch=lambda *args: seen.append('post'))
    assert seen == []
    _launch(context, 'claude', _residency(_spec(), None), post_launch=lambda *args: seen.append('post'))
    assert seen == ['post']


def test_common_launch_entrypoint_starts_the_worker(context, tmp_path, monkeypatch):
    home = tmp_path / 'home'
    home.mkdir()
    workspace = tmp_path / 'workspace'
    workspace.mkdir()
    monkeypatch.setattr(policy, 'driver', lambda provider: _Driver())
    monkeypatch.setattr(tmux_runtime, 'apply_ccb_pane_identity', lambda *args, **kwargs: None)
    launched, written = [], []

    class Backend:
        _socket_name = 'ccb-test'
        _socket_path = '/tmp/ccb-test.sock'

        def respawn_pane(self, pane_id, *, cmd, cwd, remain_on_exit):
            launched.append(cmd)

    launcher = ProviderRuntimeLauncher(
        provider=PROVIDER, launch_mode='simple_tmux',
        prepare_launch_context=lambda context, spec, plan, runtime_dir, prepared_state: prepared_state,
        build_start_cmd=lambda command, spec, runtime_dir, launch_session_id, prepared_state=None: (
            f'export HOME={home}; claude --continue'),
        build_session_payload=lambda *args: {'provider': PROVIDER},
    )
    tmux_runtime.launch_runtime(
        context, NS(reset_context=False), _spec(), NS(workspace_path=workspace), launcher,
        backend_factory=lambda **kwargs: Backend(),
        pane_title_marker_fn=lambda context, spec: 'CCB-alpha',
        launch_session_id_fn=lambda agent_name: LAUNCH,
        create_detached_tmux_pane_fn=lambda *args, **kwargs: pytest.fail('unexpected detached pane'),
        pane_meets_minimum_size_fn=lambda *args, **kwargs: True,
        best_effort_kill_tmux_pane_fn=lambda *args, **kwargs: None,
        write_session_file_fn=lambda **kwargs: written.append(kwargs),
        assigned_pane_id='%1', allow_detached_fallback=False,
    )
    _, argv, options = _worker(context, launched[0])
    assert argv[4] == policy.signature(_spec())
    assert options['cwd'] == str(workspace.resolve()) and options['launch'] == LAUNCH
    payload = written[0]['provider_payload']
    assert payload['ccb_worker_signature'] == argv[4]
    assert payload['ccb_worker_mode'] == 'auto'
    assert payload['ccb_worker_socket'] == options['socket']


def test_launcher_bridge_program_is_replaced_by_a_plain_worker_command(context):
    """Codex starts an interactive remote/local bridge program; a worker asks for its plain command."""
    home = context.project.project_root / 'home'
    home.mkdir()
    bridge = ('export CCB_CODEX_MANAGED_REMOTE=1; rm -f marker; if [ -S sock ]; then '
              'exec codex --remote unix://sock; fi; exec codex')
    seen = []

    def build_start_cmd(command, spec, runtime_dir, launch_session_id, *, prepared_state=None):
        plain = prepared_state.get(residency.WORKER_LAUNCH_KEY)
        seen.append(plain)
        return f'export CODEX_HOME={home}; ' + ('codex' if plain else bridge)

    launcher = ProviderRuntimeLauncher(
        provider='codex', launch_mode='codex_tmux',
        prepare_launch_context=lambda context, spec, plan, runtime_dir, prepared_state: prepared_state,
        build_start_cmd=build_start_cmd,
        build_session_payload=lambda *args: {'codex_home': str(home)},
    )
    cmd, payload, prepared = _launch(context, '', _spec(provider='codex'), launcher=launcher)
    assert seen == [True] and residency.WORKER_LAUNCH_KEY not in prepared
    _, argv, options = _worker(context, cmd)
    assert options['argv'] == ['codex'] and payload['provider'] == 'codex'
    ignoring = _standard_launcher(f'export CODEX_HOME={home}; {bridge}', provider='codex')
    with pytest.raises(residency.Refused, match='command_shape_unsupported'):
        _launch(context, '', _spec(provider='codex'), launcher=ignoring)


def test_codex_launcher_emits_no_bridge_program_for_a_worker_launch(monkeypatch, tmp_path):
    from provider_backends.codex.launcher_runtime.command_runtime import service as codex_service

    bridge = {'codex_app_server_enabled': True, 'codex_app_server_socket': '/example/sock',
              'codex_app_server_remote_marker': '/example/marker',
              'codex_app_server_command': ['codex', 'app-server', '--listen', 'unix:///example/sock']}
    monkeypatch.setattr(codex_service, '_codex_args', lambda *args, **kwargs: ['codex'])
    monkeypatch.setattr(codex_service, '_env_map', lambda *args, **kwargs: {'CODEX_HOME': '/example/home'})
    monkeypatch.setattr(codex_service, '_caller_shell_config_args', lambda env_map: [])
    prepared = {'project_root': str(tmp_path)}

    def start():
        return codex_service.build_start_cmd(
            NS(restore=False, auto_permission=False, reset_context=False), _spec(provider='codex'), tmp_path, LAUNCH,
            load_resolved_provider_profile_fn=lambda runtime_dir: None,
            prepare_codex_home_overrides_fn=lambda *args, **kwargs: {},
            provider_start_parts_fn=lambda provider: ['codex'],
            load_resume_session_id_fn=lambda *args, **kwargs: None,
            build_codex_shell_prefix_fn=lambda **kwargs: [],
            supports_managed_app_server_fn=lambda parts: True,
            build_managed_app_server_command_fn=lambda args, *, runtime_dir: (
                'rm -f marker; exec codex --remote', dict(bridge)),
            prepared_state=prepared,
        )

    assert start() == 'export CODEX_HOME=/example/home; rm -f marker; exec codex --remote'
    assert prepared['codex_app_server_enabled'] is True
    prepared['ccb_worker_launch'] = True
    assert start() == 'export CODEX_HOME=/example/home; codex'
    assert prepared['codex_app_server_enabled'] is False


# -- the native Pi terminal -----------------------------------------------------------------


def _native_driver(monkeypatch, calls, *, available=True):
    """Stand in for ``pi_native``: every load is recorded; it validates nothing, or is missing."""
    def load(provider, native=False):
        calls.append(('load', provider, native))
        if not available:
            raise ValueError('driver_unavailable')
        return NS(validate=lambda argv: calls.append(('native', list(argv))))
    monkeypatch.setattr(residency.supervisor, 'load', load)


def _validated(calls, kind):
    """A driver module stand-in that records the argv it was asked to validate."""
    return NS(validate=lambda argv: calls.append((kind, list(argv))))


def _pi_home(context):
    home = context.project.project_root / 'home'
    home.mkdir()
    return f'export HOME={home}; pi'


@pytest.mark.parametrize('mode', ['auto', 'ondemand'])
@pytest.mark.parametrize('asked', ['agent', 'process'])
def test_pi_worker_keeps_the_pane_terminal_for_the_native_tui(context, monkeypatch, mode, asked):
    """``CCB_PI_NATIVE_TUI=1`` on the Agent record, or on the launching process for a history that must
    keep its launch signature: stdin stays the pane's terminal and the native driver validates argv."""
    template = _pi_home(context)
    calls = []
    _native_driver(monkeypatch, calls)
    monkeypatch.delenv(residency.NATIVE_TUI_ENV, raising=False)
    spec = _spec(provider='pi')
    if asked == 'agent':
        spec = replace(spec, env={**spec.env, residency.NATIVE_TUI_ENV: '1'})
    else:
        monkeypatch.setenv(residency.NATIVE_TUI_ENV, '1')
    spec = _residency(spec, mode)
    cmd, payload, prepared = _launch(context, template, spec, driver=_validated(calls, 'mailbox'))
    _, argv, options = _worker(context, cmd, stdin_null=False)
    assert options.pop('native_tui') is True and options['mode'] == mode
    assert calls == [('load', 'pi', True), ('native', ['pi'])]  # the native driver's rules alone validate argv
    assert argv[4] == policy.signature(spec)
    assert payload['ccb_worker_signature'] == prepared['ccb_worker_signature'] == argv[4]
    bound = policy.signature(_residency(_spec(provider='pi'), mode))  # a history bound before the key existed
    assert (argv[4] == bound) is (asked == 'process')  # only the launching process's environment keeps it
    assert (residency.NATIVE_TUI_ENV in spec.env) is (asked == 'agent')


@pytest.mark.parametrize('value', [None, '', '0'])
def test_pi_worker_without_the_native_tui_keeps_stdin_closed(context, monkeypatch, value):
    template = _pi_home(context)
    calls = []
    if value is None:
        monkeypatch.delenv(residency.NATIVE_TUI_ENV, raising=False)
    else:
        monkeypatch.setenv(residency.NATIVE_TUI_ENV, value)
    cmd, _, _ = _launch(context, template, _spec(provider='pi'), driver=_validated(calls, 'mailbox'))
    _, _, options = _worker(context, cmd)
    assert supervisor.NATIVE_TUI not in options and calls == [('mailbox', ['pi'])]


def test_the_agents_own_native_tui_choice_outranks_the_launching_process(context, monkeypatch):
    template = _pi_home(context)
    calls = []
    _native_driver(monkeypatch, calls)
    monkeypatch.setenv(residency.NATIVE_TUI_ENV, '1')
    off = replace(_spec(provider='pi'), env={'CCB_RESIDENCY': 'auto', residency.NATIVE_TUI_ENV: '0'})
    _, _, options = _worker(context, _launch(context, template, off, driver=_validated(calls, 'mailbox'))[0])
    assert supervisor.NATIVE_TUI not in options and calls == [('mailbox', ['pi'])]
    monkeypatch.setenv(residency.NATIVE_TUI_ENV, '0')
    calls.clear()
    on = replace(_spec(provider='pi'), env={'CCB_RESIDENCY': 'auto', residency.NATIVE_TUI_ENV: '1'})
    _, _, options = _worker(context, _launch(context, template, on)[0], stdin_null=False)
    assert options['native_tui'] is True and calls == [('load', 'pi', True), ('native', ['pi'])]


@pytest.mark.parametrize('value', ['true', 'yes', '2'])
@pytest.mark.parametrize('asked', ['agent', 'process'])
def test_an_unreadable_native_tui_value_refuses_the_worker(context, monkeypatch, value, asked):
    template = _pi_home(context)
    spec = _spec(provider='pi')
    if asked == 'agent':
        spec = replace(spec, env={**spec.env, residency.NATIVE_TUI_ENV: value})
    else:
        monkeypatch.setenv(residency.NATIVE_TUI_ENV, value)
    with pytest.raises(residency.Refused) as refused:
        _launch(context, template, spec)
    assert refused.value.reason == 'native_tui_invalid'


def test_another_provider_ignores_the_native_tui_and_a_missing_native_driver_refuses(context, monkeypatch):
    home = context.project.project_root / 'home'
    home.mkdir()
    monkeypatch.setenv(residency.NATIVE_TUI_ENV, '1')
    calls = []
    spec = replace(_spec(), env={'CCB_RESIDENCY': 'auto', residency.NATIVE_TUI_ENV: '1'})
    cmd, _, _ = _launch(context, f'export HOME={home}; claude', spec, driver=_validated(calls, 'mailbox'))
    _, _, options = _worker(context, cmd)
    assert supervisor.NATIVE_TUI not in options and calls == [('mailbox', ['claude'])]
    _native_driver(monkeypatch, calls, available=False)
    with pytest.raises(residency.Refused) as refused:
        _launch(context, f'export HOME={home}; pi', _spec(provider='pi'))
    assert refused.value.reason == 'native_driver_unavailable'  # never a silent mailbox worker
