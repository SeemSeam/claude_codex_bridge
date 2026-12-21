"""Launch integration for dedicated residency workers (every Provider except OMP).

Opt-in only, through ``agents.<name>.env.CCB_RESIDENCY``. The standard provider
launcher still prepares the private home, credentials, projected environment
and caller identity; this module keeps that ``export``/``unset`` prefix verbatim
and replaces only the interactive provider command with the supervisor::

    <standard prefix>; export HOME=… TMPDIR=…; exec python -I supervisor.py \
        <lease> <signature> '<options json, never the environment>' < /dev/null

The pane process is the supervisor and it never reads the terminal, unless a Pi
worker is asked for its native terminal — by the Agent's ``CCB_PI_NATIVE_TUI='1'``
or by the launching process's environment: then stdin stays the pane's terminal
and the options carry ``native_tui``. Paths keep the standard launcher's
spelling, so the options agree with the environment it exported. A launch that
asked for a worker but cannot run one safely is refused and nothing else is
started in its place. A Provider without a verified driver, a protected Agent or
another host or backend stays an ordinary pane and records why.
"""
from __future__ import annotations

from dataclasses import replace
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import stat
import sys

from provider_command_defaults import _PROVIDER_START_ENV_VARS, provider_start_parts
from provider_core.contracts import ProviderRuntimeLauncher
from storage.path_helpers import (
    pathname_unix_socket_supported,
    runtime_socket_root,
    unix_socket_path_is_safe,
)

from . import policy, supervisor, transport

SIDECAR_KEYS = ('ccb_worker_socket', 'ccb_worker_signature', 'ccb_worker_mode')
REASON_KEY = 'ccb_residency_reason'
WORKER_LAUNCH_KEY = 'ccb_worker_launch'
MANAGED_GUARD = 'residency-guard.json'
TMUX_BACKEND = 'tmux'
# A Pi worker may keep the pane's own terminal for Pi's native editor: the Agent's ``CCB_PI_NATIVE_TUI``,
# or the launching process's, asks for it with ``1``.
NATIVE_TUI_ENV = 'CCB_PI_NATIVE_TUI'
NATIVE_TUI_PROVIDER = 'pi'

# The environment variable naming the private home when a launcher keeps the
# account HOME and isolates the Provider through its own variable instead.
_HOME_VARIABLES = {'codex': 'CODEX_HOME'}
_NAME = re.compile(r'[A-Za-z_][A-Za-z0-9_]*\Z')
_OPERATOR = ';|&<>()`\n'
_OPENCODE_ASKS = {'*': 'ask'}
_OPENCODE_READONLY = {'read': 'allow', 'glob': 'allow', 'grep': 'allow', 'list': 'allow', 'todowrite': 'allow'}


class Refused(ValueError):
    """A launch that asked for a worker cannot be run safely; nothing replaces it."""

    def __init__(self, reason: str, detail: str = '') -> None:
        self.reason = reason
        super().__init__(f'CCB residency worker refused: {reason}' + (f' ({detail})' if detail else ''))


def wrap_runtime_launcher(launcher, *, context, spec):
    """Return launcher, or the same launcher starting a worker when the Agent opts in.

    The standard launcher's ``prepare_runtime``, ``resolve_run_cwd`` and
    ``prepare_launch_context`` run unchanged. Only the provider command, the
    provider post-launch hook and the session payload differ, and only for a
    worker. OMP keeps its M5 launcher untouched.
    """
    if (not isinstance(launcher, ProviderRuntimeLauncher)
            or launcher.provider == policy.LEGACY_OMP_PROVIDER or spec.provider == policy.LEGACY_OMP_PROVIDER):
        return launcher
    guarded = managed_history(context, spec)

    def build_start_cmd(command, spec, runtime_dir, launch_session_id, *, prepared_state=None):
        mode = _worker_mode(spec, prepared_state)
        if mode is not None:
            # A launcher that starts an interactive bridge program (Codex) hands over its plain command.
            prepared_state[WORKER_LAUNCH_KEY] = True
        try:
            template = launcher.build_start_cmd(
                command, spec, runtime_dir, launch_session_id, prepared_state=prepared_state
            )
        finally:
            if mode is not None:
                prepared_state.pop(WORKER_LAUNCH_KEY, None)
        return _start_cmd(mode, context, guarded, command, spec, runtime_dir, launch_session_id, prepared_state, template)

    def build_session_payload(context, spec, plan, runtime_dir, run_cwd, pane_id, pane_title_marker,
                              start_cmd, launch_session_id, prepared_state):
        payload = launcher.build_session_payload(
            context, spec, plan, runtime_dir, run_cwd, pane_id, pane_title_marker, start_cmd,
            launch_session_id, prepared_state,
        )
        for key in (*SIDECAR_KEYS, REASON_KEY):
            if key in prepared_state:
                payload[key] = prepared_state[key]
        if SIDECAR_KEYS[1] in prepared_state:
            payload.setdefault('provider', spec.provider)
        return payload

    changes = dict(build_start_cmd=build_start_cmd, build_session_payload=build_session_payload)
    if launcher.post_launch is not None:
        def post_launch(backend, pane_id, runtime_dir, launch_session_id, prepared_state):
            # A worker has no interactive bridge to attach to its pane.
            if SIDECAR_KEYS[1] not in prepared_state:
                return launcher.post_launch(backend, pane_id, runtime_dir, launch_session_id, prepared_state)
            return None
        changes['post_launch'] = post_launch
    return replace(launcher, **changes)


def managed_history(context, spec) -> bool:
    """True when a worker owns native history for this Agent's provider state.

    The supervisor alone writes the guard. One that cannot be read, or that
    belongs to another Agent or project, refuses every launch: no pane may be
    started over it. A guard without a bound session leaves both an ordinary
    and a worker launch free.
    """
    path = Path(context.paths.agent_provider_state_dir(spec.name, spec.provider)) / MANAGED_GUARD
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
        raise Refused('guard_invalid', str(path))
    try:
        data = json.loads(path.read_bytes())
    except (OSError, ValueError):
        raise Refused('guard_invalid', str(path)) from None
    session = data.get('session_id') if isinstance(data, dict) else None
    if not isinstance(data, dict) or type(data.get('version')) is not int or data['version'] != 1:
        raise Refused('guard_invalid', str(path))
    if data.get('actor') != spec.name or data.get('project_id') != context.project.project_id:
        raise Refused('guard_identity_mismatch', f'{path} belongs to another Agent or project; '
                     'restore the matching Agent name and project, or use a new Agent')
    if data.get('phase') not in ('opening', 'resident', 'hibernated') or not (
            session is None or (isinstance(session, str) and session and session.strip() == session
                                and len(session) <= 256 and not re.search(r'[\x00-\x20\x7f]', session))):
        raise Refused('guard_invalid', str(path))
    return session is not None


def split_command(command: str, executable: list[str]) -> tuple[dict[str, str], str, str]:
    """Split a provider start command into its environment and the command itself.

    Returns the environment the leading ``export``/``unset`` statements leave
    (a later assignment or unset wins), those statements verbatim as the
    prefix, and the provider invocation that follows. That invocation must be
    a plain call of ``executable``: a shell operator or expansion is not a
    command whose environment could be kept.
    """
    exports: dict[str, str] = {}
    cut = len(command)
    for begin, end in _statements(command):
        tokens = _tokens(command[begin:end])
        kind = _environment_statement(tokens)
        if kind is None:
            cut = begin
            break
        if kind == 'export':
            for token in tokens[1:]:
                name, _, value = token.partition('=')
                exports[name] = value
        elif kind == 'unset':
            for name in tokens[1:]:
                exports.pop(name, None)
    tail = command[cut:].strip()
    if _tokens(tail)[:len(executable)] != list(executable):
        raise Refused('command_shape_unsupported')
    quote = ''
    for char in tail:
        if quote:
            if char == quote:
                quote = ''
            elif quote == '"' and char in '$`':
                raise Refused('command_shape_unsupported')
        elif char in '\'"':
            quote = char
        elif char in _OPERATOR or char == '$':
            raise Refused('command_shape_unsupported')
    return exports, command[:cut].strip().rstrip(';').strip(), tail


def _worker_mode(spec, prepared_state) -> str | None:
    """The worker mode this launch asks for once policy and terminal backend are known, or None."""
    want = policy.requested(spec)
    if want not in policy.WORKER_MODES or policy.reason(spec):
        return None
    if not isinstance(prepared_state, dict):
        raise Refused('prepared_state_required')
    if str(prepared_state.get('ccb_backend_impl') or TMUX_BACKEND).strip() != TMUX_BACKEND:
        return None
    return want


def _start_cmd(mode, context, guarded, command, spec, runtime_dir, launch_session_id, prepared_state, template) -> str:
    if mode is not None:
        return _worker_command(context, command, spec, runtime_dir, launch_session_id, prepared_state, template, mode)
    # A protected Agent, a Provider without a driver or another backend stays what it was.
    note = ''
    if policy.requested(spec) in policy.WORKER_MODES:
        note = policy.reason(spec) or 'backend_unsupported'
    return _ordinary(guarded, spec, prepared_state, note, template)


def _ordinary(guarded, spec, prepared_state, note, template) -> str:
    if guarded:
        raise Refused(
            'managed_history_guarded',
            f'{spec.name} keeps its native session in a residency worker; restore CCB_RESIDENCY '
            'auto or ondemand for this Agent so the worker resumes that session, or use a new Agent',
        )
    if isinstance(prepared_state, dict):
        for key in (*SIDECAR_KEYS, REASON_KEY):
            prepared_state.pop(key, None)
        if note:
            prepared_state[REASON_KEY] = note
    return template


def _worker_command(context, command, spec, runtime_dir, launch_session_id, prepared_state, template, mode) -> str:
    del runtime_dir
    provider = spec.provider
    # Overrides chosen for an interactive pane have no checked meaning for a
    # worker, so an opt-in launch carrying them fails instead of dropping them.
    if str(getattr(spec, 'provider_command_template', None) or '').strip():
        raise Refused('command_template_unsupported')
    if getattr(command, 'reset_context', False):
        raise Refused('reset_context_unsupported')
    if str(os.environ.get(_PROVIDER_START_ENV_VARS.get(provider, ''), '') or '').strip():
        raise Refused('start_command_override')
    for key in (*SIDECAR_KEYS, REASON_KEY):
        prepared_state.pop(key, None)
    executable = [str(part) for part in provider_start_parts(provider)]
    argv = [*executable, *(str(arg) for arg in spec.startup_args)]
    native = _native_tui(provider, spec)
    if native:
        try:
            validate = supervisor.load(provider, native=True).validate
        except ValueError as exc:
            raise Refused('native_driver_unavailable', str(exc)) from None
    else:
        validate = policy.driver(provider).validate
    try:
        validate(argv)
    except ValueError as exc:
        raise Refused('driver_argv_rejected', str(exc)) from None
    exports, prefix, _ = split_command(template, executable)
    state_dir = Path(context.paths.agent_provider_state_dir(spec.name, provider))
    try:
        state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    except OSError as exc:
        raise Refused('worker_directory_unavailable', f'{state_dir}: {type(exc).__name__}') from None
    home = exports.get('HOME') or exports.get(_HOME_VARIABLES.get(provider, ''))
    if not home or not os.path.isabs(home) or not os.path.isdir(home):
        raise Refused('home_unmanaged')
    owned = [f'export HOME={shlex.quote(home)}'] if 'HOME' not in exports else []
    temporary = exports.get('TMPDIR')
    if temporary is None or not _within(temporary, home, state_dir):
        temporary = state_dir / 'tmp'
        _private_directory(temporary)
        owned.append(f'export TMPDIR={shlex.quote(str(temporary))}')
    if provider == 'opencode':
        config = _opencode_config(exports, state_dir, argv)
        owned.append(f'export OPENCODE_CONFIG={shlex.quote(str(config))}')
    socket = _socket(context, spec, state_dir)
    run_cwd = os.path.realpath(str(prepared_state.get('run_cwd') or ''))
    if not os.path.isdir(run_cwd):
        raise Refused('cwd_unavailable')
    signature = policy.signature(spec)
    options = {
        'provider': provider,
        'actor': spec.name,
        'cwd': run_cwd,
        'home': home,
        'state_dir': str(state_dir),
        'argv': argv,
        'socket': str(socket),
        'launch': str(launch_session_id),
        'mode': mode,
        'project_id': str(context.project.project_id),
    }
    if native:
        options[supervisor.NATIVE_TUI] = True
    if mode == policy.AUTO and getattr(spec, 'implicit_residency', False):
        # The project's implicit ``auto`` opens nothing for an Agent that holds no native session: a
        # fresh one has no durable checkpoint before its first turn and could neither hibernate nor
        # be stopped until then. A bound session is still restored at launch; the supervisor decides.
        options[supervisor.COLD_IF_UNBOUND] = True
    raw = json.dumps(options, sort_keys=True, separators=(',', ':'))
    try:
        supervisor.options(raw)
    except ValueError as exc:
        raise Refused('options_invalid', str(exc)) from None
    lease = str(context.paths.ccbd_lease_path)
    try:
        lease_project = supervisor.read_lease(lease).get('project_id')
    except (OSError, ValueError) as exc:
        raise Refused('lease_unavailable', type(exc).__name__) from None
    if lease_project != options['project_id']:
        raise Refused('lease_project_mismatch')
    worker = [_python(), '-I', str(Path(supervisor.__file__).resolve()), lease, signature, raw]
    prepared_state.update(zip(SIDECAR_KEYS, (str(socket), signature, mode)))
    redirect = '' if native else ' < /dev/null'  # the native terminal reads the pane's own keyboard
    return '; '.join(part for part in (
        prefix, *owned, 'exec ' + ' '.join(shlex.quote(part) for part in worker) + redirect
    ) if part)


def _native_tui(provider: str, spec) -> bool:
    """Whether this launch asks for Pi's native terminal beside its worker.

    The Agent's own ``CCB_PI_NATIVE_TUI`` decides; absent from the Agent record, the launching
    process's environment does, so an existing native history keeps the launch signature it was
    bound under. Only a Pi worker has a native terminal; another Provider ignores both. ``'0'`` or
    an empty value keeps the mailbox worker; anything else is refused, never guessed: a terminal
    that was meant to be interactive must not silently run as a mailbox.
    """
    if provider != NATIVE_TUI_PROVIDER:
        return False
    env = dict(getattr(spec, 'env', None) or {})
    value = str((env if NATIVE_TUI_ENV in env else os.environ).get(NATIVE_TUI_ENV) or '').strip()
    if not value or value == '0':
        return False
    if value == '1':
        return True
    raise Refused('native_tui_invalid', f'{NATIVE_TUI_ENV} must be 1, 0 or absent, not {value!r}')


def _statements(text: str):
    """Yield the ``(begin, end)`` offsets of each ``;``- or newline-separated statement."""
    quote = ''
    escaped = False
    begin = 0
    for index, char in enumerate(text):
        if quote:
            if escaped:
                escaped = False
            elif quote == '"' and char == '\\':
                escaped = True
            elif char == quote:
                quote = ''
        elif char in '\'"':
            quote = char
        elif char in ';\n':
            yield begin, index
            begin = index + 1
    yield begin, len(text)


def _tokens(text: str) -> list[str]:
    try:
        return shlex.split(text)
    except ValueError:
        raise Refused('command_shape_unsupported') from None


def _environment_statement(tokens: list[str]) -> str | None:
    """``'export'``, ``'unset'`` or ``''`` for an empty statement; None for anything else."""
    if not tokens:
        return ''
    if tokens[0] == 'export' and len(tokens) > 1 and all(
            '=' in token and _NAME.fullmatch(token.partition('=')[0]) for token in tokens[1:]):
        return 'export'
    if tokens[0] == 'unset' and len(tokens) > 1 and all(_NAME.fullmatch(token) for token in tokens[1:]):
        return 'unset'
    return None


def _within(path: str, *roots) -> bool:
    real = os.path.realpath(path)
    return any(real == os.path.realpath(root) or real.startswith(os.path.realpath(root) + os.sep) for root in roots)


def _private_directory(path: Path) -> None:
    """A directory of this user that group and others cannot write."""
    try:
        path.mkdir(mode=0o700, exist_ok=True)
        transport.owner_directory(path)
    except OSError as exc:
        raise Refused('worker_directory_unsafe', f'{path}: {type(exc).__name__}') from None


def _python() -> str:
    """The interpreter running this launch; the pane has no shell PATH to rely on."""
    python = str(sys.executable or '')
    if not os.path.isabs(python) or not os.path.isfile(python) or not os.access(python, os.X_OK):
        raise Refused('python_unavailable', python or 'sys.executable is empty')
    return os.path.realpath(python)


def _opencode_config(exports: dict[str, str], state_dir: Path, argv: list[str]) -> Path:
    """The launcher's OpenCode config plus a profile that asks before side effects.

    OpenCode's built-in agents run bash and edits without asking, which an
    unattended worker must not inherit. The worker reads its own copy of the
    config the standard launcher generated; a profile the operator already
    pinned is kept and the driver validates it.
    """
    config = {}
    source = exports.get('OPENCODE_CONFIG')
    if source and os.path.isfile(source):
        try:
            config = json.loads(Path(source).read_text(encoding='utf-8'))
        except (OSError, ValueError):
            config = None
    if not isinstance(config, dict):
        raise Refused('config_unreadable', str(source))
    agent = 'build'
    for index, part in enumerate(argv):
        if part == '--agent' and index + 1 < len(argv):
            agent = argv[index + 1]
        elif part.startswith('--agent='):
            agent = part.partition('=')[2]
    agents = config.get('agent')
    if not isinstance(agents, dict):
        agents = config['agent'] = {}
    entry = agents.get(agent)
    if not isinstance(entry, dict) or not isinstance(entry.get('permission'), dict):
        agents[agent] = dict(entry if isinstance(entry, dict) else {},
                             permission=dict(_OPENCODE_ASKS, **_OPENCODE_READONLY))
    target = state_dir / 'residency' / 'opencode-config.json'
    _private_directory(target.parent)
    transport.atomic_json(target, config)
    return target


def _socket(context, spec, state_dir: Path) -> Path:
    """The worker's control socket: beside the guard, or under the short runtime root."""
    primary = state_dir / 'residency' / 'worker.sock'
    if unix_socket_path_is_safe(primary) and pathname_unix_socket_supported(primary):
        _private_directory(primary.parent)
        return primary
    root = runtime_socket_root()
    try:
        root.mkdir(mode=0o755, parents=True, exist_ok=True)
        transport.owner_directory(root)
    except OSError as exc:
        raise Refused('socket_directory_unsafe', f'{root}: {type(exc).__name__}') from None
    directory = root / f'ccb-worker-{os.getuid()}'
    _private_directory(directory)
    socket = directory / f'{context.paths.project_socket_key}-{spec.name}-{spec.provider}.sock'
    if unix_socket_path_is_safe(socket):
        return socket
    # A deeper runtime root leaves no room for a readable name. One socket per project, actor and
    # provider is kept through a digest of the whole identity; ``w-`` never begins a readable name.
    identity = f'{context.paths.project_id}\0{spec.name}\0{spec.provider}'
    socket = directory / f'w-{hashlib.sha256(identity.encode()).hexdigest()[:16]}.sock'
    if not unix_socket_path_is_safe(socket):
        raise Refused('socket_path_too_long', str(socket))
    return socket


__all__ = ['MANAGED_GUARD', 'REASON_KEY', 'Refused', 'SIDECAR_KEYS', 'managed_history', 'split_command', 'wrap_runtime_launcher']
