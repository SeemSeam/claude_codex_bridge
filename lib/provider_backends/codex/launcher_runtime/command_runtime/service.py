from __future__ import annotations

import json
import os
import shlex
from pathlib import Path
from typing import Callable

from agents.policy import should_restore_provider_history
from cli.services.role_command_policy import role_command_policy_for_spec, role_command_policy_requires_enforcement
from provider_core.caller_env import caller_context_env, export_env_clause, provider_user_session_env
from provider_core.runtime_shared import apply_provider_command_template
from provider_backends.codex.runtime_artifacts import codex_runtime_artifact_layout
from provider_backends.codex.session_authority import (
    current_memory_projection_fingerprint,
    current_provider_authority_fingerprint,
)
from provider_profiles.codex_home_config import codex_api_authority

from ..session_paths import session_file_for_runtime_dir


def build_start_cmd(
    command,
    spec,
    runtime_dir: Path,
    launch_session_id: str,
    *,
    load_resolved_provider_profile_fn: Callable[[Path], object | None],
    prepare_codex_home_overrides_fn: Callable[..., dict[str, str]],
    provider_start_parts_fn: Callable[[str], list[str]],
    load_resume_session_id_fn: Callable[..., str | None],
    load_linked_continuation_session_id_fn: Callable[..., str | None] | None = None,
    build_codex_shell_prefix_fn: Callable[..., list[str]],
    supports_session_fork_fn: Callable[[tuple[str, ...]], bool] | None = None,
    supports_managed_app_server_fn: Callable[[tuple[str, ...]], bool] | None = None,
    build_managed_app_server_command_fn: Callable[..., tuple[str, dict[str, object]]] | None = None,
    prepared_state: dict[str, object] | None = None,
) -> str:
    profile = load_resolved_provider_profile_fn(runtime_dir)
    launch_context = prepared_state if isinstance(prepared_state, dict) else {}
    launch_context.pop('ccb_continuation_launch_mode', None)
    launch_context['ccb_codex_auto_restore'] = False
    project_root = _path_or_none(launch_context.get('project_root'))
    if project_root is None:
        raise RuntimeError('Codex launch requires prepare_launch_context before build_start_cmd')
    codex_home_overrides = prepare_codex_home_overrides_fn(
        runtime_dir,
        profile,
        refresh_home=False,
        project_root=project_root,
        agent_name=spec.name,
        workspace_path=_path_or_none(launch_context.get('workspace_path')),
    )
    provider_start_parts = provider_start_parts_fn('codex')
    env_map = _env_map(
        runtime_dir,
        launch_session_id,
        spec=spec,
        profile=profile,
        codex_home_overrides=codex_home_overrides,
    )
    caller_config_args = _caller_shell_config_args(env_map)
    codex_args = _codex_args(
        command,
        spec,
        runtime_dir,
        profile=profile,
        provider_start_parts=provider_start_parts,
        load_resume_session_id_fn=load_resume_session_id_fn,
        load_linked_continuation_session_id_fn=load_linked_continuation_session_id_fn,
        supports_session_fork_fn=supports_session_fork_fn,
        launch_context=launch_context,
        caller_config_args=caller_config_args,
    )
    # herdr backend 适配：CODEX_TERMINAL 按实际后端设置
    backend_impl = str(prepared_state.get('ccb_backend_impl', '')).strip()
    if backend_impl and backend_impl != 'tmux':
        env_map['CODEX_TERMINAL'] = backend_impl
    prefix_parts = build_codex_shell_prefix_fn(profile=profile)
    exports = ' '.join(f'{key}={shlex.quote(str(value))}' for key, value in env_map.items() if str(value).strip())
    if exports:
        prefix_parts.append(f'export {exports}')
    managed_enabled = bool(
        # A residency worker owns app-server itself and its pane runs the supervisor,
        # so the interactive remote/local bridge program is never emitted for it.
        not launch_context.get('ccb_worker_launch')
        and not str(spec.provider_command_template or '').strip()
        # Codex 0.145.0 advertises both `--remote` and `fork`, but combining
        # them can open a fresh thread whose session metadata has no
        # `forked_from_id`.  That silently drops the context while CCB records
        # a native fork continuation.  Keep authority-changing forks on the
        # native local CLI until the remote surface proves fork semantics.
        and str(launch_context.get('ccb_continuation_launch_mode') or '').strip() != 'fork'
        # The Codex CLI rejects permission overrides combined with a remote
        # resume ("Permission overrides are not supported when resuming a
        # remote task"). Keep the requested permission policy effective by
        # resuming on the native local CLI instead (#346).
        and not _remote_resume_blocked_by_permission_overrides(codex_args)
        and supports_managed_app_server_fn is not None
        and build_managed_app_server_command_fn is not None
        and supports_managed_app_server_fn(tuple(provider_start_parts))
    )
    if managed_enabled:
        cmd, managed_state = build_managed_app_server_command_fn(codex_args, runtime_dir=runtime_dir)
        # Remote tools execute in the server, whose command does not inherit
        # the UI's CLI overrides. Apply the same narrow identity projection.
        managed_state['codex_app_server_command'] = [
            *managed_state['codex_app_server_command'], *caller_config_args,
        ]
        launch_context.update(managed_state)
        launch_context['codex_app_server_env'] = dict(env_map)
        launch_context['codex_app_server_unset_env'] = [
            part.split(None, 1)[1]
            for part in prefix_parts
            if part.startswith('unset ') and len(part.split(None, 1)) == 2
        ]
    else:
        launch_context['codex_app_server_enabled'] = False
        cmd = ' '.join(shlex.quote(str(part)) for part in codex_args)
        cmd = apply_provider_command_template(cmd, spec.provider_command_template)
    if (launch_context.get('codex_pane_lease') and command.restore
            and not getattr(command, 'reset_context', False) and backend_impl == 'tmux'
            and not launch_context.get('ccb_continuation_launch_mode')
            and (managed_enabled or _remote_resume_blocked_by_permission_overrides(codex_args))
            and not any(key in env_map for key in ('VISUAL', 'EDITOR'))):
        from .managed_app_server import build_native_pane_command
        from provider_backends.residency.local_editor import control_socket
        from provider_backends.residency.pane_terminal import terminal_command

        native, session_id = build_native_pane_command(codex_args, runtime_dir, launch_context,
                                                       managed=managed_enabled)
        if native:
            from provider_backends.codex.native_pane_process import with_profile_api

            editor = control_socket(runtime_dir, launch_session_id, 'codex')
            public_env = {key: value for key, value in env_map.items() if key != 'OPENAI_API_KEY'}
            unsets = [part[6:] for part in prefix_parts if part.startswith('unset ')]
            child = '; '.join([*prefix_parts, native])
            wrapper = dict(editor=editor, lease=launch_context['codex_pane_lease'],
                           record=launch_context['codex_pane_record'], actor=spec.name,
                           project=launch_context['codex_pane_project'], launch=launch_session_id, frontend='codex')
            persisted_child = '; '.join([*(f'unset {key}' for key in unsets if key != 'OPENAI_API_KEY'),
                                         export_env_clause(public_env), with_profile_api(runtime_dir, native)])
            launch_context.update(codex_pane_terminal=True, codex_resume_id=session_id,
                                  codex_native_app_server=managed_enabled,
                                  codex_residency_socket=str(editor), codex_native_invocation=native,
                                  codex_native_env=public_env, codex_native_unsets=unsets,
                                  codex_persisted_start_cmd=terminal_command(persisted_child, **wrapper))
            return terminal_command(child, **wrapper)
    if prefix_parts:
        return f"{'; '.join(prefix_parts)}; {cmd}"
    return cmd


def _caller_shell_config_args(env_map: dict[str, str]) -> list[str]:
    """Keep CCB routing identity under restrictive Codex shell policies.

    Launch-only leaf overrides preserve inherit/include_only/exclude and all
    unrelated user set entries without writing external provider config.
    Never project the full provider environment (which may contain secrets).
    """
    args: list[str] = []
    for key in (
        'CCB_CALLER_ACTOR',
        'CCB_CALLER_RUNTIME_DIR',
        'CCB_SESSION_ID',
        'CCB_CALLER_PROJECT_ROOT',
        'CCB_CALLER_PROJECT_ID',
        'CODEX_RUNTIME_DIR',
    ):
        if key in env_map:
            args.extend(['-c', f'shell_environment_policy.set.{key}={json.dumps(str(env_map[key]), ensure_ascii=False)}'])
    return args


def build_codex_shell_prefix(*, profile, provider_api_env_keys_fn: Callable[[str], list[str]]) -> list[str]:
    if profile is None:
        return []
    if not profile.inherit_api:
        cleared = set(provider_api_env_keys_fn('codex'))
    else:
        cleared = _explicit_api_owned_names(profile)
    return [f'unset {key}' for key in sorted(cleared)]


# Long flags and short aliases of the Codex CLI permission overrides, in all
# supported spellings. Each maps to the value arity it consumes.
_CODEX_PERMISSION_OVERRIDE_FLAGS: dict[str, int] = {
    '--ask-for-approval': 1,  # also --ask-for-approval=never
    '-a': 1,
    '--sandbox': 1,  # also --sandbox=read-only
    '-s': 1,
    '--dangerously-bypass-hook-trust': 0,
    '--dangerously-bypass-approvals-and-sandbox': 0,
    '--approve-for-me': 0,
}

# Config override keys that change permission behavior via `-c key=value`.
_CODEX_PERMISSION_OVERRIDE_CONFIG_KEYS = {
    'sandbox_mode',
    'approval_policy',
}


def _codex_permission_overrides_present(tokens: list[str]) -> bool:
    """True when any permission override appears in [tokens].

    Handles space-separated values (`--sandbox read-only`), attached values
    (`--sandbox=read-only`), short aliases (`-s`, `-a`), the standalone
    permission switches, and `-c sandbox_mode=... / approval_policy=...`
    config overrides in both `-c key=value` and `-c=key=value` spellings.
    Option values are never mistaken for subcommands.
    """
    expecting_config_value = False
    for token in tokens:
        if expecting_config_value:
            expecting_config_value = False
            if _is_permission_config_key(token):
                return True
            continue
        name, _, attached_value = token.partition('=')
        if name == '-c' or name == '--config':
            if attached_value:
                if _is_permission_config_key(attached_value):
                    return True
            else:
                expecting_config_value = True
            continue
        if _CODEX_PERMISSION_OVERRIDE_FLAGS.get(name) is not None:
            return True
    return False


def _is_permission_config_key(value: str) -> bool:
    key = str(value or '').partition('=')[0].strip().lower()
    return key in _CODEX_PERMISSION_OVERRIDE_CONFIG_KEYS
    return False


def _remote_resume_blocked_by_permission_overrides(codex_args: list[str]) -> bool:
    """True when a resume is requested together with permission overrides.

    The Codex CLI refuses `resume <id>` under `--remote` whenever permission
    override flags are present ("Permission overrides are not supported when
    resuming a remote task"). CCB must not silently strip the requested
    policy to force the remote path; instead the resume runs on the native
    local CLI where the policy stays effective (#346).
    """
    for index, token in enumerate(codex_args):
        if token != 'resume':
            continue
        # Terminal `resume <id>` (single argument continuation), as produced
        # by _codex_args; ignore unrelated occurrences.
        if index + 2 == len(codex_args):
            return _codex_permission_overrides_present(codex_args[:index])
    return False


def _path_or_none(value: object) -> Path | None:
    raw = str(value or '').strip()
    if not raw:
        return None
    try:
        return Path(raw).expanduser()
    except Exception:
        return None


def _codex_args(
    command,
    spec,
    runtime_dir: Path,
    *,
    profile,
    provider_start_parts,
    load_resume_session_id_fn,
    load_linked_continuation_session_id_fn=None,
    supports_session_fork_fn=None,
    launch_context: dict[str, object] | None = None,
    caller_config_args: list[str] | None = None,
) -> list[str]:
    codex_args = list(provider_start_parts)
    codex_args.extend(['-c', 'disable_paste_burst=true'])
    if role_command_policy_requires_enforcement(role_command_policy_for_spec(spec)):
        codex_args.extend(['--ask-for-approval', 'never', '--sandbox', 'read-only'])
    elif command.auto_permission:
        codex_args.extend(
            [
                '--ask-for-approval',
                'never',
                '--sandbox',
                'danger-full-access',
                '--dangerously-bypass-hook-trust',
            ]
        )
    codex_args.extend(spec.startup_args)
    # Current launch identity wins over inherited/stale startup values, and
    # options must precede the terminal resume/fork subcommand.
    codex_args.extend(caller_config_args or [])
    if should_restore_provider_history(spec.restore_default, cli_restore=command.restore):
        handoff = (launch_context or {}).get('codex_resume_binding_source') == 'retired_worker'
        if handoff:
            session_id = launch_context['codex_resume_session_id']
        else:
            session_id = load_resume_session_id_fn(
                spec,
                runtime_dir,
                profile,
                current_fingerprint=current_provider_authority_fingerprint(profile, runtime_dir=runtime_dir),
                current_memory_fingerprint=current_memory_projection_fingerprint(runtime_dir),
            )
        if session_id:
            codex_args.extend(['resume', session_id])
            if launch_context is not None:
                launch_context['ccb_codex_auto_restore'] = True
        elif load_linked_continuation_session_id_fn is not None:
            continuation_id = load_linked_continuation_session_id_fn(
                spec,
                runtime_dir,
                current_fingerprint=current_provider_authority_fingerprint(
                    profile,
                    runtime_dir=runtime_dir,
                ),
            )
            if (
                continuation_id
                and supports_session_fork_fn is not None
                and supports_session_fork_fn(tuple(provider_start_parts))
            ):
                codex_args.extend(['fork', continuation_id])
                if launch_context is not None:
                    launch_context['ccb_continuation_launch_mode'] = 'fork'
                    launch_context['ccb_codex_auto_restore'] = True
    return codex_args


def _env_map(runtime_dir: Path, launch_session_id: str, *, spec, profile, codex_home_overrides: dict[str, str]) -> dict[str, str]:
    artifacts = codex_runtime_artifact_layout(runtime_dir)
    inherited_api_env = _inherited_api_env(profile=profile)
    explicit_env: dict[str, str] = {}
    if profile is not None:
        explicit_env.update(profile.env)
    explicit_env.update(spec.env)
    explicit_env.pop('model_catalog_json', None)
    if codex_api_authority(profile) is not None:
        explicit_env.pop('OPENAI_BASE_URL', None)
        explicit_env.pop('OPENAI_API_BASE', None)
    session_file = session_file_for_runtime_dir(runtime_dir)
    session_binding_env = (
        {'CCB_SESSION_FILE': str(session_file)}
        if session_file is not None
        else {}
    )
    return {
        **provider_user_session_env(),
        **inherited_api_env,
        'RUST_LOG': 'off',
        **explicit_env,
        'CODEX_RUNTIME_DIR': str(runtime_dir),
        'CODEX_INPUT_FIFO': str(artifacts.input_fifo),
        'CODEX_OUTPUT_FIFO': str(artifacts.output_fifo),
        'CODEX_TERMINAL': 'tmux',
        **codex_home_overrides,
        **session_binding_env,
        **caller_context_env(actor=spec.name, runtime_dir=runtime_dir, launch_session_id=launch_session_id),
    }


def _inherited_api_env(*, profile) -> dict[str, str]:
    if profile is not None and not profile.inherit_api:
        return {}
    explicitly_owned = _explicit_api_owned_names(profile)
    return {
        key: value
        for key, value in os.environ.items()
        if key in {
            'OPENAI_API_KEY',
            'OPENAI_BASE_URL',
            'OPENAI_API_BASE',
            'OPENAI_ORG_ID',
            'OPENAI_ORGANIZATION',
        }
        and key not in explicitly_owned
        and str(value).strip()
    }


def _explicit_api_owned_names(profile) -> set[str]:
    if profile is None:
        return set()
    env = {
        str(key): str(value)
        for key, value in dict(getattr(profile, 'env', {}) or {}).items()
        if str(value).strip()
    }
    groups = (
        {'OPENAI_API_KEY'},
        {'OPENAI_BASE_URL', 'OPENAI_API_BASE'},
        {'OPENAI_ORG_ID', 'OPENAI_ORGANIZATION'},
    )
    owned: set[str] = set()
    for group in groups:
        if group & set(env):
            owned.update(group)
    return owned


__all__ = ['build_codex_shell_prefix', 'build_start_cmd']
