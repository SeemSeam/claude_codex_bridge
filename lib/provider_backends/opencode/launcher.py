from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import json
import os
import shlex
import sys
from pathlib import Path

from agents.models import AgentSpec, normalize_agent_name
from agents.policy import should_restore_provider_history
from cli.context import CliContext
from cli.models import ParsedStartCommand
from provider_core.caller_env import (
    caller_context_env,
    export_env_clause,
    join_env_prefix,
    magic_context_storage_env,
    provider_user_session_env,
)
from provider_core.contracts import ProviderRuntimeLauncher
from provider_core.memory_projection import write_projection_event_and_marker
from provider_core.inherited_skills import packaged_inherited_skill_file
from provider_core.one_way_inheritance import copy_regular_file, ensure_private_directory
from provider_core.source_home import current_provider_source_home
from provider_core.runtime_shared import apply_provider_command_template, provider_start_parts
from provider_profiles import load_resolved_provider_profile
from project_memory import materialize_runtime_memory_bundle
from project_memory.hashing import sha256_text
from storage.atomic import atomic_write_text
from workspace.models import WorkspacePlan


_OPENCODE_UNCHANGED_SIGNATURE_FIELDS = (
    'path',
    'config_path',
    'bundle_path',
    'sha256',
    'config_sha256',
    'warnings',
    'config_merge_status',
    'config_merge_reason',
    'skill_path',
    'skill_sha256',
)
_OPENCODE_SKIPPED_SIGNATURE_FIELDS = (
    'reason',
    'path',
    'config_path',
    'bundle_path',
    'sha256',
    'config_sha256',
    'warnings',
    'skill_path',
    'skill_sha256',
)
_OPENCODE_SESSION_FLAGS = {'--continue', '-c', '--session', '-s'}
_OPENCODE_SESSION_PREFIXES = ('--continue=', '--session=')


def build_runtime_launcher() -> ProviderRuntimeLauncher:
    return ProviderRuntimeLauncher(
        provider='opencode',
        launch_mode='simple_tmux',
        prepare_launch_context=prepare_launch_context,
        build_start_cmd=build_start_cmd,
        build_session_payload=build_session_payload,
    )


def prepare_launch_context(
    context: CliContext,
    spec: AgentSpec,
    plan: WorkspacePlan,
    runtime_dir: Path,
    prepared_state: dict[str, object],
) -> dict[str, object]:
    del runtime_dir
    payload = dict(prepared_state)
    payload['agent_name'] = spec.name
    payload['project_root'] = str(context.project.project_root)
    payload['workspace_path'] = str(prepared_state.get('run_cwd') or plan.workspace_path)
    payload['agent_events_path'] = str(context.paths.agent_events_path(spec.name))
    state_dir = context.paths.agent_provider_state_dir(spec.name, 'opencode')
    payload['opencode_state_dir'] = str(state_dir)
    payload['opencode_config_path'] = str(state_dir / 'opencode.json')
    payload['opencode_api_url'] = os.environ.get('CCB_OPENCODE_API_URL', '').strip()
    version = os.environ.get('CCB_OPENCODE_API_VERSION', '1').strip()
    if version not in {'1', '2'}:
        raise RuntimeError('CCB_OPENCODE_API_VERSION must be 1 or 2')
    payload['opencode_api_version'] = int(version)
    payload['opencode_api_password_env'] = os.environ.get('CCB_OPENCODE_API_PASSWORD_ENV', '').strip()
    payload.update(_opencode_state_payload(state_dir))
    if getattr(spec, 'native_residency', False):
        from ccbd.interactive_hibernation import record_path
        from provider_core.pathing import session_filename_for_agent
        from terminal_runtime.retained_frame import read_record

        previous = read_record(context.paths.ccb_dir / session_filename_for_agent('opencode', spec.name))
        expected_cwd = Path(payload['workspace_path']).resolve()
        if (previous.get('agent_name') != spec.name or previous.get('ccb_project_id') != context.project.project_id
                or previous.get('active') is False or previous.get('terminal') != 'tmux'
                or previous.get('opencode_data_home') != payload['opencode_data_home']
                or Path(previous.get('work_dir') or '').resolve() != expected_cwd):
            raise RuntimeError('opencode exact session is not bound to this workspace')
        payload['opencode_previous_session_id'] = previous.get('opencode_session_id')
        payload['opencode_pane_project'] = context.project.project_id
        payload['opencode_pane_lease'] = context.paths.ccbd_lease_path
        payload['opencode_pane_record'] = record_path(context.paths, spec.name)
    return payload


def build_start_cmd(
    command: ParsedStartCommand,
    spec: AgentSpec,
    runtime_dir,
    launch_session_id: str,
    *,
    prepared_state: dict[str, object] | None = None,
) -> str:
    runtime_dir = Path(runtime_dir)
    launch_context = prepared_state or {}
    project_root = _path_or_none(launch_context.get('project_root'))
    if project_root is None:
        raise RuntimeError('OpenCode launch requires prepare_launch_context before build_start_cmd')
    from opencode_runtime.git_excludes import ensure_runtime_excludes
    import warnings
    roots = {project_root.resolve(), Path(str(launch_context.get('workspace_path') or project_root)).resolve()}
    protection_warnings = []
    for root in sorted(roots):
        protection_warnings.extend(ensure_runtime_excludes(root))
    launch_context['opencode_snapshot_protection_warnings'] = list(dict.fromkeys(protection_warnings))
    for warning in launch_context['opencode_snapshot_protection_warnings']:
        warnings.warn(warning, RuntimeWarning, stacklevel=2)
    profile = load_resolved_provider_profile(runtime_dir)
    state_dir = _path_or_none(launch_context.get('opencode_state_dir'))
    if state_dir is None:
        config_path = _path_or_none(launch_context.get('opencode_config_path'))
        state_dir = config_path.parent if config_path is not None else None
    if state_dir is None:
        raise RuntimeError('OpenCode launch requires a managed provider-state directory')
    state_payload = _opencode_state_payload(state_dir)
    launch_context.update(state_payload)
    opencode_env = _opencode_private_env(state_dir)
    _materialize_opencode_auth(
        Path(opencode_env['XDG_DATA_HOME']) / 'opencode',
        profile=profile,
    )
    opencode_env = {
        'OPENCODE_DISABLE_AUTOUPDATE': 'true',
        **opencode_env,
        **_opencode_memory_env(_path_or_none(launch_context.get('opencode_config_path')), profile),
    }
    cmd_parts = provider_start_parts('opencode')
    native = _native_terminal_enabled(command, spec, launch_context)
    if native:
        opencode_env.update(_native_terminal_env(launch_context, spec, Path(runtime_dir), launch_session_id))
    if launch_context.get('opencode_api_version') == 2:
        from opencode_runtime.native_v2 import OpenCodeV2State
        api_url = str(launch_context.get('opencode_api_url') or '')
        OpenCodeV2State(api_url, str(launch_context.get('workspace_path') or project_root),
                        password_env=launch_context.get('opencode_api_password_env'))
        parts = [*cmd_parts, *spec.startup_args]
        def option(names):
            values = []
            for index, part in enumerate(parts):
                if part in names and index + 1 < len(parts):
                    values.append(parts[index + 1])
                for name in names:
                    if part.startswith(name + '='):
                        values.append(part[len(name) + 1:])
            if len(values) > 1:
                raise RuntimeError('Ambiguous OpenCode v2 startup binding')
            return values[0] if values else ''
        session_id = option({'--session', '-s'})
        server = option({'--server'})
        if (not session_id or not session_id.startswith('ses_') or
                any(part.split('=', 1)[0] in {'--continue', '-c', '--standalone'} for part in parts)):
            raise RuntimeError('OpenCode v2 native transport requires explicit --session ses_... without --continue/--standalone')
        if server and server.rstrip('/') != api_url.rstrip('/'):
            raise RuntimeError('OpenCode v2 TUI and state reader must use the same --server')
        if not server:
            cmd_parts.extend(['--server', api_url])
        launch_context['opencode_session_id'] = session_id
    elif not native and _should_auto_continue(command, spec, cmd_parts):
        cmd_parts.append('--continue')
    cmd_parts.extend(spec.startup_args)
    cmd = ' '.join(shlex.quote(str(part)) for part in cmd_parts)
    cmd = apply_provider_command_template(cmd, spec.provider_command_template)
    env_prefix = join_env_prefix(
        export_env_clause(provider_user_session_env()),
        export_env_clause(magic_context_storage_env("opencode")),
        export_env_clause(opencode_env),
        export_env_clause(
            caller_context_env(actor=spec.name, runtime_dir=runtime_dir, launch_session_id=launch_session_id)
        ),
    )
    password_env = str(launch_context.get('opencode_api_password_env') or '')
    if launch_context.get('opencode_api_version') == 2 and password_env:
        env_prefix = join_env_prefix(env_prefix, f'export OPENCODE_PASSWORD="${{{password_env}}}"')
    start = f'{env_prefix}; {cmd}' if env_prefix else cmd
    if not native:
        return start
    from provider_backends.residency.pane_terminal import terminal_command

    launch_context['opencode_restart_command'] = start
    if selected := launch_context['opencode_session_id']:
        start = f'{start} --session {shlex.quote(selected)}'
    launch_context['opencode_pane_terminal'] = True
    return terminal_command(
        start, editor=launch_context['opencode_residency_socket'], lease=launch_context['opencode_pane_lease'],
        record=launch_context['opencode_pane_record'], actor=spec.name, project=launch_context['opencode_pane_project'],
        launch=launch_session_id,
    )


def _native_terminal_enabled(command, spec, prepared):
    if (not getattr(spec, 'native_residency', False) or sys.platform != 'linux'
            or prepared.get('ccb_backend_impl') != 'tmux' or not command.restore
            or getattr(command, 'reset_context', False)):
        return False
    from provider_backends.opencode.interactive_residency import terminal_supported

    if not terminal_supported(spec, prepared):
        raise RuntimeError('opencode native residency requires the managed local TUI and state')
    return True


def _native_terminal_env(prepared, spec, runtime_dir, launch_id):
    from provider_backends.opencode.interactive_residency import exact_session
    from provider_backends.residency.local_editor import control_socket
    from storage.atomic import atomic_write_json

    prepared['opencode_session_id'] = exact_session(
        Path(prepared['opencode_data_home']), Path(prepared['workspace_path']).resolve(),
        prepared.get('opencode_resume_session_id') or prepared.get('opencode_previous_session_id'), allow_empty=True,
    )
    endpoint = control_socket(runtime_dir, launch_id, 'opencode')
    config = runtime_dir / 'ccb-native-tui.json'
    plugin = Path(__file__).with_name('native_residency.mjs')
    atomic_write_json(config, {'plugin': [[str(plugin), {
        'actor': spec.name, 'launch': launch_id, 'socket': str(endpoint),
    }]]})
    prepared['opencode_residency_socket'] = str(endpoint)
    return {'OPENCODE_TUI_CONFIG': str(config)}


def build_session_payload(
    context: CliContext,
    spec: AgentSpec,
    plan: WorkspacePlan,
    runtime_dir,
    run_cwd,
    pane_id: str,
    pane_title_marker: str,
    start_cmd: str,
    launch_session_id: str,
    prepared_state: dict[str, object],
) -> dict[str, object]:
    prepared = prepared_state or {}
    native = {}
    if prepared.get('opencode_restart_command'):
        native = dict(
            opencode_restart_command=prepared['opencode_restart_command'],
            opencode_residency_socket=prepared['opencode_residency_socket'],
            opencode_native_residency=True,
            opencode_pane_terminal=prepared['opencode_pane_terminal'],
        )
    return {
        'ccb_session_id': launch_session_id,
        'agent_name': spec.name,
        'provider': 'opencode',
        'ccb_project_id': context.project.project_id,
        'runtime_dir': str(runtime_dir),
        'completion_artifact_dir': str(runtime_dir / 'completion'),
        'terminal': 'tmux',
        'tmux_session': pane_id,
        'pane_id': pane_id,
        'pane_title_marker': pane_title_marker,
        'workspace_path': str(plan.workspace_path),
        'work_dir': str(run_cwd),
        'start_dir': str(context.project.project_root),
        'start_cmd': start_cmd,
        'opencode_state_dir': str(prepared.get('opencode_state_dir') or ''),
        'opencode_data_home': str(prepared.get('opencode_data_home') or ''),
        'opencode_storage_root': str(prepared.get('opencode_storage_root') or ''),
        'opencode_log_root': str(prepared.get('opencode_log_root') or ''),
        'opencode_snapshot_protection_warnings': list(prepared.get('opencode_snapshot_protection_warnings') or []),
        'opencode_api_url': str(prepared.get('opencode_api_url') or ''),
        'opencode_api_version': int(prepared.get('opencode_api_version') or 1),
        'opencode_api_password_env': str(prepared.get('opencode_api_password_env') or ''),
        **({'opencode_session_id': str(prepared['opencode_session_id'])} if prepared.get('opencode_session_id') else {}),
        **native,
    }


def _opencode_state_payload(state_dir: Path) -> dict[str, str]:
    state = Path(state_dir).expanduser()
    data_home = state / 'data'
    return {
        'opencode_state_dir': str(state),
        'opencode_data_home': str(data_home),
        'opencode_storage_root': str(data_home / 'opencode' / 'storage'),
        'opencode_log_root': str(data_home / 'opencode' / 'log'),
    }


def _opencode_private_env(state_dir: Path) -> dict[str, str]:
    state = ensure_private_directory(Path(state_dir).expanduser())
    home = state / 'home'
    data_home = state / 'data'
    config_home = state / 'config'
    state_home = state / 'state'
    cache_home = state / 'cache'
    for path in (
        home,
        data_home,
        data_home / 'opencode',
        data_home / 'opencode' / 'storage',
        data_home / 'opencode' / 'log',
        config_home,
        state_home,
        cache_home,
    ):
        ensure_private_directory(path)
    env = {
        'HOME': str(home),
        'XDG_DATA_HOME': str(data_home),
        'XDG_CONFIG_HOME': str(config_home),
        'XDG_STATE_HOME': str(state_home),
        'XDG_CACHE_HOME': str(cache_home),
        'OPENCODE_STORAGE_ROOT': str(data_home / 'opencode' / 'storage'),
        'OPENCODE_LOG_ROOT': str(data_home / 'opencode' / 'log'),
    }
    if 'WSL_DISTRO_NAME' in os.environ:
        env['USERPROFILE'] = str(home)
        env['LOCALAPPDATA'] = str(data_home)
        env['APPDATA'] = str(config_home)
        additions = (
            'HOME/p:USERPROFILE/p:LOCALAPPDATA/p:APPDATA/p:'
            'XDG_DATA_HOME/p:XDG_CONFIG_HOME/p:XDG_STATE_HOME/p:XDG_CACHE_HOME/p:'
            'OPENCODE_STORAGE_ROOT/p:OPENCODE_LOG_ROOT/p'
        )
        existing = os.environ.get('WSLENV', '')
        env['WSLENV'] = f'{additions}:{existing}' if existing else additions
    return env


def _materialize_opencode_auth(target_root: Path, *, profile) -> None:
    if profile is not None and not bool(getattr(profile, 'inherit_auth', True)):
        return
    source_home = current_provider_source_home()
    source_roots: list[Path] = []
    if not os.environ.get('CCB_SOURCE_HOME') and not _managed_provider_caller():
        for env_name in ('XDG_DATA_HOME', 'LOCALAPPDATA', 'APPDATA'):
            candidate = _path_or_none(os.environ.get(env_name))
            if candidate is not None and candidate not in source_roots:
                source_roots.append(candidate)
    source_roots.extend([
        source_home / '.local' / 'share' / 'opencode',
        source_home / 'Library' / 'Application Support' / 'opencode',
        source_home / 'AppData' / 'Local' / 'opencode',
        source_home / 'AppData' / 'Roaming' / 'opencode',
    ])
    source_roots = [
        root if root.name.lower() == 'opencode' else root / 'opencode'
        for root in source_roots
    ]
    for filename in ('auth.json', 'account.json'):
        source = next(
            (
                root / filename
                for root in source_roots
                if (root / filename).is_file() and not (root / filename).is_symlink()
            ),
            None,
        )
        if source is None:
            continue
        try:
            copy_regular_file(source, Path(target_root) / filename)
        except OSError:
            continue


def _managed_provider_caller() -> bool:
    return any(
        str(os.environ.get(name) or '').strip()
        for name in (
            'CCB_CALLER_ACTOR',
            'CCB_CALLER_RUNTIME_DIR',
            'CCB_SESSION_FILE',
            'CCB_SESSION_ID',
        )
    )


def _should_auto_continue(command: ParsedStartCommand, spec: AgentSpec, cmd_parts: list[str]) -> bool:
    if not should_restore_provider_history(spec.restore_default, cli_restore=command.restore):
        return False
    return not (_has_opencode_session_selector(cmd_parts) or _has_opencode_session_selector(spec.startup_args))


def _has_opencode_session_selector(parts: tuple[str, ...] | list[str]) -> bool:
    for part in parts:
        token = str(part or '').strip()
        if not token:
            continue
        if token in _OPENCODE_SESSION_FLAGS:
            return True
        if token.startswith(_OPENCODE_SESSION_PREFIXES):
            return True
    return False


def materialize_opencode_memory_config(
    *,
    project_root: Path,
    agent_name: str,
    workspace_path: Path | None,
    config_path: Path | None,
    profile,
    event_path: Path | None,
    marker_path: Path,
) -> 'OpenCodeMemoryConfigResult':
    if config_path is None:
        result = _memory_projection_result(
            status='failed',
            reason='missing_config_path',
            path=Path(''),
        )
        _record_memory_projection_event(result, event_path=event_path, marker_path=marker_path, agent_name=agent_name)
        return OpenCodeMemoryConfigResult(env={})
    inherit_memory = _inherits_memory(profile)
    skill_bridge = _bridge_opencode_ask_skill(
        project_root=project_root,
        agent_name=agent_name,
        enabled=True,
    )
    if not inherit_memory and not skill_bridge.instruction:
        _remove_file(config_path)
        result = _memory_projection_result(
            status='skipped',
            reason='inherit_context_disabled',
            path=Path(''),
            config_path=config_path,
            skill_path=skill_bridge.path,
            skill_sha256=skill_bridge.sha256,
            warnings=skill_bridge.warnings,
        )
        _record_memory_projection_event(result, event_path=event_path, marker_path=marker_path, agent_name=agent_name)
        return OpenCodeMemoryConfigResult(env={})

    materialization = None
    bridge = _OpenCodeMemoryBridge(path=Path(''), instruction='', unchanged=True)
    if inherit_memory:
        materialization = materialize_runtime_memory_bundle(
            project_root,
            agent_name=agent_name,
            provider='opencode',
            workspace_path=workspace_path,
        )
        if not materialization.sha256 or not _path_is_set(materialization.path):
            result = _memory_projection_result(
                status='failed',
                reason='bundle_write_failed',
                path=Path(materialization.path or ''),
                config_path=config_path,
                source_count=len(materialization.sources),
                warnings=(*materialization.warnings, *skill_bridge.warnings),
                skill_path=skill_bridge.path,
                skill_sha256=skill_bridge.sha256,
            )
            _record_memory_projection_event(result, event_path=event_path, marker_path=marker_path, agent_name=agent_name)
            return OpenCodeMemoryConfigResult(env={})

        bridge = _bridge_opencode_memory_bundle(
            project_root=project_root,
            agent_name=agent_name,
            source_bundle_path=materialization.path,
        )
        if not _path_is_set(bridge.path):
            warnings = (*materialization.warnings, *bridge.warnings, *skill_bridge.warnings)
            result = _memory_projection_result(
                status='failed',
                reason='bridge_write_failed',
                path=Path(''),
                config_path=config_path,
                sha256=materialization.sha256,
                source_count=len(materialization.sources),
                warnings=warnings,
                skill_path=skill_bridge.path,
                skill_sha256=skill_bridge.sha256,
            )
            _record_memory_projection_event(result, event_path=event_path, marker_path=marker_path, agent_name=agent_name)
            return OpenCodeMemoryConfigResult(env={})

    rendered_config = _render_opencode_config(
        project_root=Path(project_root).expanduser(),
        memory_instruction=bridge.instruction,
        skill_instructions=(skill_bridge.instruction,) if skill_bridge.instruction else (),
    )
    config_unchanged = _text_file_sha256(config_path) == rendered_config.sha256
    if not config_unchanged:
        try:
            atomic_write_text(config_path, rendered_config.text)
        except OSError as exc:
            materialization_warnings = materialization.warnings if materialization is not None else ()
            warnings = (*materialization_warnings, *bridge.warnings, *skill_bridge.warnings, *rendered_config.warnings)
            result = _memory_projection_result(
                status='failed',
                reason=type(exc).__name__,
                path=_first_path(bridge.path, skill_bridge.path),
                config_path=config_path,
                sha256=materialization.sha256 if materialization is not None else '',
                config_sha256=rendered_config.sha256,
                source_count=len(materialization.sources) if materialization is not None else 0,
                warnings=warnings,
                error_detail=str(exc),
                bundle_path=materialization.path if materialization is not None else None,
                project_config_path=rendered_config.project_config_path,
                project_config_sha256=rendered_config.project_config_sha256,
                config_merge_status=rendered_config.merge_status,
                config_merge_reason=rendered_config.merge_reason,
                skill_path=skill_bridge.path,
                skill_sha256=skill_bridge.sha256,
            )
            _record_memory_projection_event(
                result,
                event_path=event_path,
                marker_path=marker_path,
                agent_name=agent_name,
            )
            _record_opencode_config_merge_failed_event(
                result,
                event_path=event_path,
                marker_path=marker_path,
                agent_name=agent_name,
            )
            return OpenCodeMemoryConfigResult(env={})

    materialization_unchanged = True if materialization is None else materialization.unchanged
    status = 'skipped' if materialization_unchanged and bridge.unchanged and skill_bridge.unchanged and config_unchanged else 'ok'
    reason = 'unchanged' if status == 'skipped' else 'written'
    materialization_warnings = materialization.warnings if materialization is not None else ()
    warnings = (*materialization_warnings, *bridge.warnings, *skill_bridge.warnings, *rendered_config.warnings)
    result = _memory_projection_result(
        status=status,
        reason=reason,
        path=_first_path(bridge.path, skill_bridge.path),
        config_path=config_path,
        sha256=materialization.sha256 if materialization is not None else '',
        config_sha256=rendered_config.sha256,
        source_count=len(materialization.sources) if materialization is not None else 0,
        warnings=warnings,
        bundle_path=materialization.path if materialization is not None else None,
        project_config_path=rendered_config.project_config_path,
        project_config_sha256=rendered_config.project_config_sha256,
        config_merge_status=rendered_config.merge_status,
        config_merge_reason=rendered_config.merge_reason,
        skill_path=skill_bridge.path,
        skill_sha256=skill_bridge.sha256,
    )
    _record_memory_projection_event(result, event_path=event_path, marker_path=marker_path, agent_name=agent_name)
    _record_opencode_config_merge_failed_event(
        result,
        event_path=event_path,
        marker_path=marker_path,
        agent_name=agent_name,
    )
    return OpenCodeMemoryConfigResult(env={'OPENCODE_CONFIG': str(config_path)})


@dataclass(frozen=True)
class OpenCodeMemoryConfigResult:
    env: dict[str, str]


@dataclass(frozen=True)
class _OpenCodeMemoryBridge:
    path: Path
    instruction: str
    unchanged: bool
    warnings: tuple[str, ...] = ()


@dataclass(frozen=True)
class _OpenCodeSkillBridge:
    path: Path
    instruction: str
    sha256: str
    unchanged: bool
    warnings: tuple[str, ...] = ()


@dataclass(frozen=True)
class _RenderedOpenCodeConfig:
    text: str
    sha256: str
    warnings: tuple[str, ...]
    merge_status: str
    merge_reason: str
    project_config_path: Path
    project_config_sha256: str


def _opencode_memory_env(config_path: Path | None, profile) -> dict[str, str]:
    if config_path is None or not _inherits_opencode_context(profile):
        return {}
    if not Path(config_path).is_file():
        return {}
    return {'OPENCODE_CONFIG': str(config_path)}


def _bridge_opencode_memory_bundle(
    *,
    project_root: Path,
    agent_name: str,
    source_bundle_path: Path,
) -> _OpenCodeMemoryBridge:
    root = Path(project_root).expanduser()
    normalized_agent = normalize_agent_name(agent_name)
    bridge_path = root / '.ccb' / 'runtime' / 'memory' / f'{normalized_agent}.md'
    instruction = f'.ccb/runtime/memory/{normalized_agent}.md'
    source_path = Path(source_bundle_path).expanduser()
    try:
        if _same_path(source_path, bridge_path):
            return _OpenCodeMemoryBridge(path=bridge_path, instruction=instruction, unchanged=True)
        text = source_path.read_text(encoding='utf-8')
        digest = sha256_text(text)
        if _text_file_sha256(bridge_path) == digest:
            return _OpenCodeMemoryBridge(path=bridge_path, instruction=instruction, unchanged=True)
        atomic_write_text(bridge_path, text)
        return _OpenCodeMemoryBridge(path=bridge_path, instruction=instruction, unchanged=False)
    except Exception as exc:
        return _OpenCodeMemoryBridge(
            path=Path(''),
            instruction=instruction,
            unchanged=False,
            warnings=(f'failed_to_write_opencode_memory_bridge: {exc}',),
        )


def _render_opencode_config(
    *,
    project_root: Path,
    memory_instruction: str,
    skill_instructions: tuple[str, ...] = (),
) -> _RenderedOpenCodeConfig:
    project_config_path = Path(project_root).expanduser() / 'opencode.json'
    project_config_sha = _text_file_sha256(project_config_path)
    payload: dict[str, object] = {}
    warnings: list[str] = []
    merge_status = 'missing'
    merge_reason = 'project_config_missing'
    if project_config_path.is_file():
        try:
            raw = json.loads(project_config_path.read_text(encoding='utf-8'))
            if isinstance(raw, dict):
                payload = _clone_json_object(raw)
                merge_status = 'ok'
                merge_reason = 'merged_project_opencode_json'
            else:
                merge_status = 'failed'
                merge_reason = 'project_config_not_object'
                warnings.append('opencode_config_merge_failed: project_config_not_object')
        except Exception as exc:
            merge_status = 'failed'
            merge_reason = type(exc).__name__
            warnings.append(f'opencode_config_merge_failed: {type(exc).__name__}: {exc}')
    payload.setdefault('$schema', 'https://opencode.ai/config.json')
    payload['autoupdate'] = False
    payload['instructions'] = _merge_instruction_entries(
        payload.get('instructions'),
        memory_instruction,
        *skill_instructions,
    )
    text = json.dumps(payload, ensure_ascii=False, indent=2) + '\n'
    return _RenderedOpenCodeConfig(
        text=text,
        sha256=sha256_text(text),
        warnings=tuple(warnings),
        merge_status=merge_status,
        merge_reason=merge_reason,
        project_config_path=project_config_path,
        project_config_sha256=project_config_sha,
    )


def _clone_json_object(payload: dict[object, object]) -> dict[str, object]:
    return {str(key): _clone_json_value(value) for key, value in payload.items()}


def _clone_json_value(value: object) -> object:
    if isinstance(value, dict):
        return _clone_json_object(value)
    if isinstance(value, list):
        return [_clone_json_value(item) for item in value]
    return value


def _merge_instruction_entries(current: object, *generated_instructions: str) -> list[str]:
    entries: list[str] = []
    if isinstance(current, str):
        entries.append(current)
    elif isinstance(current, list):
        for item in current:
            if isinstance(item, str):
                entries.append(item)
    merged: list[str] = []
    seen: set[str] = set()
    for entry in (*entries, *generated_instructions):
        stripped = str(entry or '').strip()
        if not stripped or stripped in seen:
            continue
        seen.add(stripped)
        merged.append(stripped)
    return merged


def _bridge_opencode_ask_skill(
    *,
    project_root: Path,
    agent_name: str,
    enabled: bool,
) -> _OpenCodeSkillBridge:
    root = Path(project_root).expanduser()
    normalized_agent = normalize_agent_name(agent_name)
    skill_path = root / '.ccb' / 'runtime' / 'skills' / normalized_agent / 'opencode' / 'ask.md'
    instruction = f'.ccb/runtime/skills/{normalized_agent}/opencode/ask.md'
    if not enabled:
        _remove_file(skill_path)
        return _OpenCodeSkillBridge(path=Path(''), instruction='', sha256='', unchanged=True)
    source = packaged_inherited_skill_file('opencode', 'ask.md')
    if not source.is_file():
        _remove_file(skill_path)
        return _OpenCodeSkillBridge(
            path=Path(''),
            instruction='',
            sha256='',
            unchanged=False,
            warnings=(f'opencode_ask_skill_missing: {source}',),
        )
    try:
        text = source.read_text(encoding='utf-8')
    except OSError as exc:
        _remove_file(skill_path)
        return _OpenCodeSkillBridge(
            path=Path(''),
            instruction='',
            sha256='',
            unchanged=False,
            warnings=(f'opencode_ask_skill_read_failed: {exc}',),
        )
    digest = sha256_text(text)
    if _text_file_sha256(skill_path) == digest:
        return _OpenCodeSkillBridge(path=skill_path, instruction=instruction, sha256=digest, unchanged=True)
    try:
        atomic_write_text(skill_path, text)
    except OSError as exc:
        return _OpenCodeSkillBridge(
            path=Path(''),
            instruction='',
            sha256='',
            unchanged=False,
            warnings=(f'opencode_ask_skill_write_failed: {exc}',),
        )
    return _OpenCodeSkillBridge(path=skill_path, instruction=instruction, sha256=digest, unchanged=False)


def _memory_projection_result(
    *,
    status: str,
    reason: str,
    path: Path,
    sha256: str = '',
    source_count: int = 0,
    warnings: tuple[str, ...] | list[str] = (),
    error_detail: str = '',
    bundle_path: Path | None = None,
    config_path: Path | None = None,
    config_sha256: str = '',
    project_config_path: Path | None = None,
    project_config_sha256: str = '',
    config_merge_status: str = '',
    config_merge_reason: str = '',
    skill_path: Path | None = None,
    skill_sha256: str = '',
) -> dict[str, object]:
    result = {
        'status': status,
        'reason': reason,
        'path': _text_or_empty(path),
        'sha256': sha256,
        'config_path': _text_or_empty(config_path),
        'config_sha256': _text_or_empty(config_sha256),
        'source_count': source_count,
        'warnings': _warning_tuple(warnings),
        'error_detail': _text_or_empty(error_detail),
        'project_config_path': _text_or_empty(project_config_path),
        'project_config_sha256': _text_or_empty(project_config_sha256),
        'config_merge_status': _text_or_empty(config_merge_status),
        'config_merge_reason': _text_or_empty(config_merge_reason),
        'skill_path': _text_or_empty(skill_path),
        'skill_sha256': _text_or_empty(skill_sha256),
    }
    if bundle_path is not None:
        result['bundle_path'] = str(bundle_path)
    return result


def _text_or_empty(value: object) -> str:
    if isinstance(value, Path) and not _path_is_set(value):
        return ''
    return str(value) if value else ''


def _text_or_default(value: object, default: str) -> str:
    text = _text_or_empty(value)
    return text if text else default


def _warning_tuple(warnings: tuple[str, ...] | list[str]) -> tuple[str, ...]:
    return tuple(text for item in warnings if (text := str(item)))


def _warning_list(result: dict[str, object]) -> list[object]:
    return list(result.get('warnings') or ())


def _record_memory_projection_event(
    result: dict[str, object],
    *,
    event_path: Path | None,
    marker_path: Path,
    agent_name: str,
) -> None:
    if event_path is None:
        return
    signature = _opencode_memory_projection_signature(result)
    marker = Path(marker_path)
    if _same_memory_projection_signature(marker, signature):
        return
    event = _opencode_memory_projection_event(result, signature, agent_name=agent_name)
    write_projection_event_and_marker(event, signature, event_path=event_path, marker_path=marker)


def _opencode_memory_projection_signature(result: dict[str, object]) -> dict[str, object]:
    return {
        'status': _text_or_default(result.get('status'), 'unknown'),
        'reason': _text_or_empty(result.get('reason')),
        'path': _text_or_empty(result.get('path')),
        'config_path': _text_or_empty(result.get('config_path')),
        'bundle_path': _text_or_empty(result.get('bundle_path')),
        'sha256': _text_or_empty(result.get('sha256')),
        'config_sha256': _text_or_empty(result.get('config_sha256')),
        'warnings': _warning_list(result),
        'config_merge_status': _text_or_empty(result.get('config_merge_status')),
        'config_merge_reason': _text_or_empty(result.get('config_merge_reason')),
        'skill_path': _text_or_empty(result.get('skill_path')),
        'skill_sha256': _text_or_empty(result.get('skill_sha256')),
    }


def _opencode_memory_projection_event(
    result: dict[str, object],
    signature: dict[str, object],
    *,
    agent_name: str,
) -> dict[str, object]:
    status = str(signature['status'])
    return {
        'record_type': 'agent_event',
        'event_type': f'opencode_memory_projection_{status}',
        'provider': 'opencode',
        'agent_name': agent_name,
        'status': status,
        'reason': signature['reason'],
        'projection_path': signature['path'],
        'config_path': signature['config_path'],
        'bundle_path': signature['bundle_path'],
        'sha256': signature['sha256'],
        'bundle_sha256': signature['sha256'],
        'config_sha256': signature['config_sha256'],
        'source_count': int(result.get('source_count') or 0),
        'warnings': signature['warnings'],
        'error_detail': _text_or_empty(result.get('error_detail')),
        'project_config_path': _text_or_empty(result.get('project_config_path')),
        'project_config_sha256': _text_or_empty(result.get('project_config_sha256')),
        'config_merge_status': signature['config_merge_status'],
        'config_merge_reason': signature['config_merge_reason'],
        'skill_path': signature['skill_path'],
        'skill_sha256': signature['skill_sha256'],
        'created_at': datetime.now(timezone.utc).isoformat().replace('+00:00', 'Z'),
    }


def _record_opencode_config_merge_failed_event(
    result: dict[str, object],
    *,
    event_path: Path | None,
    marker_path: Path,
    agent_name: str,
) -> None:
    if event_path is None or result.get('config_merge_status') != 'failed':
        return
    signature = _opencode_config_merge_failed_signature(result)
    marker = Path(marker_path).with_name('opencode-config-merge.json')
    if _same_memory_projection_signature(marker, signature):
        return
    event = _opencode_config_merge_failed_event(result, signature, agent_name=agent_name)
    write_projection_event_and_marker(event, signature, event_path=event_path, marker_path=marker)


def _opencode_config_merge_failed_signature(result: dict[str, object]) -> dict[str, object]:
    return {
        'status': 'failed',
        'reason': _text_or_empty(result.get('config_merge_reason')),
        'project_config_path': _text_or_empty(result.get('project_config_path')),
        'project_config_sha256': _text_or_empty(result.get('project_config_sha256')),
    }


def _opencode_config_merge_failed_event(
    result: dict[str, object],
    signature: dict[str, object],
    *,
    agent_name: str,
) -> dict[str, object]:
    return {
        'record_type': 'agent_event',
        'event_type': 'opencode_config_merge_failed',
        'provider': 'opencode',
        'agent_name': agent_name,
        'status': 'failed',
        'reason': signature['reason'],
        'project_config_path': signature['project_config_path'],
        'project_config_sha256': signature['project_config_sha256'],
        'warnings': _warning_list(result),
        'created_at': datetime.now(timezone.utc).isoformat().replace('+00:00', 'Z'),
    }


def _same_memory_projection_signature(path: Path, payload: dict[str, object]) -> bool:
    existing = _read_memory_projection_signature(path)
    if existing is None:
        return False
    if existing == payload:
        return True
    if payload.get('status') == 'skipped' and payload.get('reason') == 'unchanged':
        has_stable_payload = bool(
            payload.get('sha256') or payload.get('skill_sha256') or payload.get('config_sha256')
        )
        return has_stable_payload and _signature_fields_match(
            existing,
            payload,
            _OPENCODE_UNCHANGED_SIGNATURE_FIELDS,
        )
    if payload.get('status') == 'skipped':
        return _signature_fields_match(existing, payload, _OPENCODE_SKIPPED_SIGNATURE_FIELDS)
    return False


def _read_memory_projection_signature(path: Path) -> dict[str, object] | None:
    try:
        existing = json.loads(Path(path).read_text(encoding='utf-8'))
    except Exception:
        return None
    return existing if isinstance(existing, dict) else None


def _signature_fields_match(
    existing: dict[str, object],
    payload: dict[str, object],
    fields: tuple[str, ...],
) -> bool:
    return all(existing.get(field) == payload.get(field) for field in fields)


def _inherits_memory(profile) -> bool:
    return True if profile is None else bool(getattr(profile, 'inherit_memory', True))


def _inherits_opencode_context(profile) -> bool:
    del profile
    return True


def _path_or_none(value: object) -> Path | None:
    raw = str(value or '').strip()
    if not raw:
        return None
    try:
        return Path(raw).expanduser()
    except Exception:
        return None


def _text_file_sha256(path: Path) -> str:
    try:
        return sha256_text(Path(path).read_text(encoding='utf-8'))
    except Exception:
        return ''


def _remove_file(path: Path) -> None:
    try:
        Path(path).unlink(missing_ok=True)
    except OSError:
        return


def _same_path(left: Path, right: Path) -> bool:
    try:
        return Path(left).expanduser().resolve() == Path(right).expanduser().resolve()
    except Exception:
        return Path(left).expanduser() == Path(right).expanduser()


def _path_is_set(path: Path | None) -> bool:
    if path is None:
        return False
    text = str(path)
    return bool(text and text != '.')


def _first_path(*paths: Path) -> Path:
    for path in paths:
        if _path_is_set(path):
            return path
    return Path('')


__all__ = ['build_runtime_launcher', 'build_start_cmd', 'materialize_opencode_memory_config']
