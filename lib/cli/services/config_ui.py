from __future__ import annotations

import difflib
import hashlib
import json
import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
import threading
import time
import webbrowser
from dataclasses import dataclass, replace
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Callable
from urllib.parse import parse_qs, urlparse

from agents.config_loader import (
    ConfigValidationError,
    render_default_project_config_text,
    render_project_config_text,
    validate_project_config,
)
from agents.config_loader_runtime.defaults_runtime.rendering_runtime.service import render_config_document_text
from agents.config_loader_runtime.io_runtime import parse_config_document_text
from agents.models import ProviderProfileSpec, parse_layout_spec
from cli.context import CliContext
from cli.models import ParsedConfigUiCommand
from cli.output import atomic_write_text
from cli.services.config_restart_intent import record_config_restart_intent
from cli.services.config_ui_residency import (
    ResidencyDaemonUnavailable,
    request_project_residency,
    residency_editor_payload,
    residency_mode_switches,
    residency_request_parameters,
    residency_restart_changes,
    residency_table_without_retired_threshold,
    residency_switch_blockers,
    residency_switch_suspects,
    residency_switch_detail,
    sanitize_residency_payload,
)
from cli.services.config_ui_settings import resolve_config_ui_settings
from cli.services.history_projects import (
    EPHEMERAL_TOKEN_SOURCE,
    HISTORY_PROJECTS_ENV,
    HISTORY_REGISTERED_VALUE,
    HistoryProjectCatalog,
    resolve_history_project_catalog,
)
from platforms.windows.herdr.surface import herdr_surface_projection_from_namespace_state
from cli.services.theme import set_theme_preference, theme_preference_payload
from platforms.windows.herdr.ccbd_surface_projection import herdr_surface_projection_passes_gate
from ccbd.services.project_namespace_state import ProjectNamespaceStateStore
from provider_core.registry import CORE_PROVIDER_NAMES, OPTIONAL_PROVIDER_NAMES
from provider_core.source_home import current_provider_source_home
from provider_model_shortcuts import supported_provider_model_shortcuts
from provider_profiles import supported_provider_api_shortcuts, validate_provider_runtime_home_uniqueness
from provider_thinking_shortcuts import provider_thinking_levels
from provider_backends.residency import policy as residency_policy


DEFAULT_IDLE_TIMEOUT_S = 30 * 60
MAX_REQUEST_BODY_BYTES = 1024 * 1024
_BROWSER_OPEN_CONFIRM_TIMEOUT_S = 2.0
_CAPABILITIES_CLI_MODELS_BUDGET_S = 0.1
_CAPABILITIES_CLI_MODELS_RETRY_S = 0.5
_PROFILE_NAME_PATTERN = re.compile(r'^[A-Za-z][A-Za-z0-9_.-]{0,63}$')
_CONFIG_UI_RELATIVE_PATH = Path('assets/config_ui/index.html')
_ASTRA_REASONING_LEVELS = ('low', 'medium', 'high', 'xhigh', 'max')
_RESIDENCY_MAX_BODY_BYTES = 4096
_MEMORY_PROJECTS_PATH = '/api/resources/memory-projects'
_RESIDENCY_PATH = '/api/residency'
_STRICT_POST_PATHS = frozenset({_MEMORY_PROJECTS_PATH, _RESIDENCY_PATH})
_ALLOWED_STORAGE_VALUE_ERROR_CODES = frozenset({
    'invalid_cwd',
    'invalid_project_path',
    'invalid_project_scope',
    'project_anchor_not_found',
    'project_anchor_invalid',
    'project_anchor_symlink',
    'workspace_binding_symlink',
    'workspace_binding_invalid',
})
_ALLOWED_STORAGE_RUNTIME_ERROR_CODES = frozenset({
    'project_identity_missing',
    'project_identity_conflict',
    'project_identity_relocated',
    'project_identity_untrusted',
    'project_runtime_untrusted',
    'project_binding_mismatch',
    'project_untrusted',
    'permission_denied',
})


@dataclass
class ConfigUiHandle:
    url: str
    summary: dict[str, object]
    _server: ThreadingHTTPServer
    _last_activity: list[float]
    _idle_timeout_s: float
    _serving: list[bool]

    def serve_forever(self) -> None:
        self._last_activity[0] = time.monotonic()
        self._server.timeout = min(1.0, max(0.05, self._idle_timeout_s))
        self._serving[0] = True
        try:
            while time.monotonic() - self._last_activity[0] < self._idle_timeout_s:
                self._server.handle_request()
        finally:
            self._serving[0] = False

    def close(self) -> None:
        if self._serving[0]:
            self._last_activity[0] = time.monotonic() - self._idle_timeout_s
            try:
                with socket.create_connection(self._server.server_address[:2], timeout=0.2):
                    pass
            except OSError:
                pass
        self._server.server_close()


def prepare_config_ui(
    context: CliContext,
    command: ParsedConfigUiCommand,
    *,
    asset_path: Path | None = None,
    token: str | None = None,
    idle_timeout_s: float = DEFAULT_IDLE_TIMEOUT_S,
    allocated_scan_action: Callable[[], dict[str, object]] | None = None,
    memory_scan_action: Callable[[], dict[str, object]] | None = None,
    residency_action: Callable[[str, str | None], dict[str, object]] | None = None,
) -> ConfigUiHandle:
    page_path = Path(asset_path) if asset_path is not None else config_ui_asset_path()
    if not page_path.is_file():
        raise RuntimeError(f'config UI asset is missing: {page_path}')
    page = page_path.read_bytes()
    project_root = context.project.project_root.resolve()
    config_path = project_root / '.ccb' / 'ccb.config'
    settings = resolve_config_ui_settings(project_root=project_root, cli_port=command.port)
    session_payload = json.dumps(
        _config_ui_session_payload(
            context,
            project_root=project_root,
            config_path=config_path,
        ),
        ensure_ascii=False,
    ).encode('utf-8')
    capabilities_cache: list[bytes | None] = [None]
    capabilities_retry_at: list[float] = [0.0]
    capabilities_last_partial: list[bytes | None] = [None]
    capabilities_probe: list[dict[str, object] | None] = [None]
    capabilities_cache_lock = threading.Lock()
    role_catalog = _config_ui_role_catalog()

    def capabilities_payload() -> bytes:
        with capabilities_cache_lock:
            if capabilities_cache[0] is not None:
                return capabilities_cache[0]
            now = time.monotonic()
            if capabilities_last_partial[0] is not None and now < capabilities_retry_at[0]:
                return capabilities_last_partial[0]
            if capabilities_probe[0] is None:
                capabilities_probe[0] = _start_provider_cli_models_probe(dict(os.environ))
            cli_models, probe_complete = _join_provider_cli_models_probe(
                capabilities_probe[0],
                budget_s=_CAPABILITIES_CLI_MODELS_BUDGET_S,
            )
            payload = json.dumps(
                config_ui_provider_capabilities(
                    project_root=project_root,
                    cli_models=cli_models,
                    roles=role_catalog,
                ),
                ensure_ascii=False,
            ).encode('utf-8')
            if probe_complete:
                capabilities_cache[0] = payload
                capabilities_probe[0] = None
            else:
                capabilities_last_partial[0] = payload
                capabilities_retry_at[0] = now + _CAPABILITIES_CLI_MODELS_RETRY_S
            return payload
    access_token = token if token is not None else settings.token or secrets.token_urlsafe(24)
    last_activity = [time.monotonic()]
    if allocated_scan_action is None:
        allocated_scan_action = lambda: _scan_allocated_storage(project_root)
    if memory_scan_action is None:
        memory_scan_action = lambda: _scan_project_memory(project_root)
    bound_root = project_root.lstat()
    history_catalog = resolve_history_project_catalog(
        project_root=project_root,
        bound_root=bound_root,
        environ=os.environ,
        token_injected=token is not None,
        token_source=settings.token_source,
    )

    authorize_registered = None
    if token is None and settings.token_source == EPHEMERAL_TOKEN_SOURCE and not os.environ.get(HISTORY_PROJECTS_ENV):
        def authorize_registered():
            return resolve_history_project_catalog(
                project_root=project_root, bound_root=bound_root,
                environ={HISTORY_PROJECTS_ENV: HISTORY_REGISTERED_VALUE},
                token_injected=False, token_source=settings.token_source,
                include_user_registry=True,
            )

    if residency_action is None:
        residency_action = lambda action, agent: request_project_residency(context, action, agent)
    handler = _handler_for(
        page=page,
        session_payload=session_payload,
        capabilities_payload=capabilities_payload,
        config_path=config_path,
        project_root=project_root,
        path_layout=getattr(context, 'paths', None),
        history_catalog=history_catalog,
        authorize_memory=authorize_registered,
        allocated_scan_action=allocated_scan_action,
        memory_scan_action=memory_scan_action,
        residency_action=residency_action,
        bound_root=bound_root,
        token=access_token,
        last_activity=last_activity,
    )
    server = ThreadingHTTPServer(('127.0.0.1', settings.port), handler)
    server.daemon_threads = True
    host, port = server.server_address[:2]
    url = f'http://{host}:{port}/?token={access_token}'
    return ConfigUiHandle(
        url=url,
        summary={
            'config_ui_status': 'serving',
            'url': f'http://{host}:{port}/',
            'bind': 'loopback',
            'token_source': 'injected' if token is not None else settings.token_source,
            'project_root': str(project_root),
            'config_path': str(config_path),
            'mode': 'editor',
        },
        _server=server,
        _last_activity=last_activity,
        _idle_timeout_s=max(0.05, float(idle_timeout_s)),
        _serving=[False],
    )


def open_config_ui_url(url: str) -> bool:
    for command in _browser_open_commands(url):
        if shutil.which(command[0]) is None:
            continue
        try:
            process = subprocess.Popen(
                command,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            try:
                return_code = process.wait(timeout=_BROWSER_OPEN_CONFIRM_TIMEOUT_S)
            except subprocess.TimeoutExpired:
                threading.Thread(
                    target=_reap_browser_open_process,
                    args=(process,),
                    daemon=True,
                ).start()
                return True
        except (OSError, subprocess.SubprocessError):
            continue
        if return_code == 0:
            return True
    try:
        if webbrowser.open(url, new=2):
            return True
    except (OSError, webbrowser.Error):
        pass
    return False


def _reap_browser_open_process(process: subprocess.Popen) -> None:
    try:
        process.wait()
    except (OSError, subprocess.SubprocessError):
        pass


def _browser_open_commands(url: str) -> tuple[tuple[str, ...], ...]:
    if _is_wsl_environment():
        return (
            ('wslview', url),
            ('cmd.exe', '/c', 'start', '', url),
            ('explorer.exe', url),
            ('xdg-open', url),
        )
    if sys.platform == 'darwin':
        return (('open', url),)
    if sys.platform.startswith(('linux', 'freebsd', 'openbsd')):
        return (
            ('sensible-browser', url),
            ('x-www-browser', url),
            ('xdg-open', url),
            ('gio', 'open', url),
        )
    return ()


def _is_wsl_environment() -> bool:
    if str(os.environ.get('WSL_DISTRO_NAME') or '').strip():
        return True
    if str(os.environ.get('WSL_INTEROP') or '').strip():
        return True
    try:
        return 'microsoft' in os.uname().release.lower()
    except (AttributeError, OSError):
        return False


def _config_ui_session_payload(
    context: CliContext,
    *,
    project_root: Path,
    config_path: Path,
) -> dict[str, object]:
    payload: dict[str, object] = {
        'schema_version': 2,
        'mode': 'editor',
        'project_root': str(project_root),
        'config_path': str(config_path),
        'config_exists': config_path.is_file(),
    }
    payload['runtime_summary'] = _config_ui_runtime_summary(project_root)
    projection = _config_ui_herdr_surface_projection(context)
    if projection is not None:
        payload['herdr_surface_projection'] = projection
        payload['config_ui_readonly_status'] = _config_ui_readonly_status(projection)
    return payload


def _config_ui_runtime_summary(project_root: Path) -> dict[str, object]:
    """Detected OS and effective ``runtime.mux.backend`` for the Config Control.

    Lets the user see before editing whether the current config targets
    ``tmux``, ``rmux``, or ``herdr`` semantics, and on which OS.  ``backend``
    is the effective ``runtime.mux.backend`` from the loaded config
    (``None`` when the config does not declare one — meaning the platform
    default backend applies).
    """
    backend: str | None = None
    try:
        from agents.config_loader import load_project_config

        loaded = load_project_config(project_root)
        config = getattr(loaded, 'config', None)
        backend = str(getattr(config, 'runtime_mux_backend', '') or '').strip() or None
    except Exception:
        backend = None
    return {
        'os_platform': _config_ui_os_platform(),
        'effective_mux_backend': backend,
    }


def _config_ui_os_platform() -> str:
    if sys.platform == 'win32':
        return 'windows'
    if sys.platform == 'darwin':
        return 'darwin'
    if sys.platform.startswith('linux'):
        return 'linux'
    return sys.platform


def _config_ui_herdr_surface_projection(context: CliContext) -> dict[str, object] | None:
    paths = getattr(context, 'paths', None)
    if paths is None:
        return None
    try:
        namespace_state = ProjectNamespaceStateStore(paths).load()
    except Exception:
        return None
    return herdr_surface_projection_from_namespace_state(namespace_state)


def _config_ui_readonly_status(projection: dict[str, object]) -> dict[str, object]:
    capability_status = str(projection.get('capability_status') or '').strip() or 'blocked'
    status = 'pass' if herdr_surface_projection_passes_gate(projection) else 'blocked'
    reason = None if status == 'pass' else f'capability_status={capability_status}'
    return {
        'status': status,
        'backend_impl': 'herdr',
        'reason': reason,
        'degraded_next_action': projection.get('degraded_next_action'),
    }


def config_ui_asset_path() -> Path:
    return Path(__file__).resolve().parents[3] / _CONFIG_UI_RELATIVE_PATH


def config_ui_provider_capabilities(
    *,
    environ: dict[str, str] | None = None,
    project_root: Path | None = None,
    codex_models_path: Path | None = None,
    pi_models_path: Path | None = None,
    cli_models: dict[str, list[str]] | None = None,
    roles: tuple[dict[str, object], ...] | list[dict[str, object]] | None = None,
) -> dict[str, object]:
    env = dict(os.environ if environ is None else environ)
    supported = set(supported_provider_model_shortcuts())
    api_supported = set(supported_provider_api_shortcuts())
    codex_models, codex_source = _codex_models(
        env,
        project_root=project_root,
        explicit_path=codex_models_path,
    )
    pi_models = _pi_models(
        explicit_path=pi_models_path,
        source_home=_pi_models_source_home(env, use_process_identity=environ is None),
    )
    discovered_cli_models = (
        {
            'opencode': _provider_cli_models('opencode', env),
            'mimo': _provider_cli_models('mimo', env),
        }
        if cli_models is None
        else cli_models
    )
    suggestions: dict[str, list[dict[str, object]]] = {
        'codex': codex_models,
        'claude': [
            _model(
                'claude-fable-5',
                'Claude Fable 5',
                reasoning_levels=list(provider_thinking_levels('claude')),
                default_reasoning_level='high',
            ),
            _model(
                'claude-opus-4-8',
                'Claude Opus 4.8',
                reasoning_levels=list(provider_thinking_levels('claude')),
                default_reasoning_level='high',
            ),
            _model(
                'claude-sonnet-5',
                'Claude Sonnet 5',
                reasoning_levels=list(provider_thinking_levels('claude')),
                default_reasoning_level='high',
            ),
            _model(
                'claude-haiku-4-5',
                'Claude Haiku 4.5',
                reasoning_levels=list(provider_thinking_levels('claude')),
                default_reasoning_level='high',
            ),
            _model(
                'sonnet',
                'Sonnet (latest alias)',
                reasoning_levels=list(provider_thinking_levels('claude')),
                default_reasoning_level='high',
            ),
            _model(
                'opus',
                'Opus (latest alias)',
                reasoning_levels=list(provider_thinking_levels('claude')),
                default_reasoning_level='high',
            ),
            _model(
                'haiku',
                'Haiku (latest alias)',
                reasoning_levels=list(provider_thinking_levels('claude')),
                default_reasoning_level='high',
            ),
        ],
        'gemini': [
            _model('gemini-3.5-flash', 'Gemini 3.5 Flash'),
            _model('gemini-3.1-pro-preview', 'Gemini 3.1 Pro Preview'),
            _model('gemini-3.1-flash-lite', 'Gemini 3.1 Flash-Lite'),
            _model('gemini-3-flash-preview', 'Gemini 3 Flash Preview'),
            _model('gemini-flash-latest', 'Gemini Flash (latest alias)'),
        ],
        'deepseek': [
            _model(
                'deepseek-v4-pro',
                'DeepSeek V4 Pro',
                reasoning_levels=['off', 'high', 'max'],
                default_reasoning_level='max',
            ),
            _model(
                'deepseek-v4-flash',
                'DeepSeek V4 Flash',
                reasoning_levels=['off', 'high', 'max'],
                default_reasoning_level='max',
            ),
        ],
        'dsh': [
            _model(
                'deepseek-v4-flash',
                'DeepSeek V4 Flash',
                reasoning_levels=list(provider_thinking_levels('dsh')),
                default_reasoning_level='high',
            ),
            _model(
                'deepseek-v4-pro',
                'DeepSeek V4 Pro',
                reasoning_levels=list(provider_thinking_levels('dsh')),
                default_reasoning_level='high',
            ),
        ],
        'opencode': [_model(model_id, model_id) for model_id in discovered_cli_models.get('opencode', [])],
        'mimo': [_model(model_id, model_id) for model_id in discovered_cli_models.get('mimo', [])],
        'pi': pi_models,
    }
    providers = []
    for provider in (*CORE_PROVIDER_NAMES, *OPTIONAL_PROVIDER_NAMES):
        model_shortcut = provider in supported
        source = 'none'
        if provider == 'codex':
            source = codex_source
        elif provider == 'claude':
            source = 'provider_aliases'
        elif provider == 'gemini':
            source = 'official_suggestions'
        elif provider == 'opencode':
            source = 'provider_cli_cache' if suggestions['opencode'] else 'provider_catalog_required'
        elif provider == 'mimo':
            source = 'provider_cli_cache' if suggestions['mimo'] else 'custom_only'
        elif provider == 'deepseek':
            source = 'deepseek_v4_and_deepcode_contract'
        elif provider == 'dsh':
            source = 'deepseek_harness_official_catalog'
        elif provider == 'pi':
            source = 'pi_models_json'
        residency_worker = provider == residency_policy.LEGACY_OMP_PROVIDER or residency_policy.supported(provider)
        providers.append(
            {
                'id': provider,
                'model_shortcut': model_shortcut,
                'api_shortcut': provider in api_supported,
                'model_source': source,
                'models': suggestions.get(provider, []),
                'custom_model': model_shortcut and provider != 'pi',
                'static_thinking': bool(provider_thinking_levels(provider)),
                'residency_worker': residency_worker,
                'residency_reason': '' if residency_worker else residency_policy.blocker(provider),
            }
        )
    role_rows = _config_ui_role_catalog() if roles is None else tuple(roles)
    return {
        'schema_version': 1,
        'providers': providers,
        'roles': list(role_rows),
        'residency_platform_supported': sys.platform == 'linux',
    }


def _config_ui_role_catalog() -> tuple[dict[str, object], ...]:
    # Role bindings are part of the same editor surface as provider/model
    # overlays. Keep the local catalog authoritative without allowing an HTTP
    # request to clone/download a missing default source.
    try:
        from rolepacks.sources import role_catalog_status

        return tuple(
            {
                'v2_selectable': _config_ui_v2_role_selectable(row.get('role_id')),
                **{
                    key: row.get(key)
                    for key in (
                        'role_id',
                        'name',
                        'description',
                        'version',
                        'installed_version',
                        'status',
                        'source',
                        'warning',
                    )
                    if key in row
                },
            }
            for row in role_catalog_status(
                refresh_default=False,
                download_missing_default=False,
            )
        )
    except Exception:
        # A missing/unavailable role source must not make the config editor
        # unusable.  The editor still preserves a currently configured role
        # and the full TOML editor remains available.
        return ()


def _config_ui_v2_role_selectable(role_id: object) -> bool:
    logical_name = str(role_id or '').strip().lower().rsplit('.', 1)[-1]
    return logical_name == 'ccb_self' or not logical_name.startswith('ccb_')


def _codex_models(
    environ: dict[str, str],
    *,
    project_root: Path | None,
    explicit_path: Path | None,
) -> tuple[list[dict[str, object]], str]:
    for path, source in _codex_models_cache_paths(
        environ,
        project_root=project_root,
        explicit_path=explicit_path,
    ):
        try:
            payload = json.loads(path.read_text(encoding='utf-8'))
        except (OSError, ValueError, TypeError):
            payload = {}
        rows = []
        for item in payload.get('models', []) if isinstance(payload, dict) else []:
            if not isinstance(item, dict) or item.get('visibility') != 'list':
                continue
            model_id = str(item.get('slug') or '').strip()
            if not model_id or not (
                model_id.startswith('gpt-5.6') or model_id in {'gpt-5.5', 'gpt-6-astra'}
            ):
                continue
            levels = []
            for level in item.get('supported_reasoning_levels') or []:
                if not isinstance(level, dict):
                    continue
                effort = str(level.get('effort') or '').strip()
                if effort:
                    levels.append(effort)
            default_level = str(item.get('default_reasoning_level') or '').strip() or None
            if model_id == 'gpt-6-astra':
                levels = [level for level in _ASTRA_REASONING_LEVELS if level in levels]
                if default_level not in levels:
                    default_level = None
            rows.append(
                _model(
                    model_id,
                    str(item.get('display_name') or model_id),
                    reasoning_levels=levels,
                    default_reasoning_level=default_level,
                    context_window_max_tokens=(
                        int(item.get('context_window'))
                        if str(item.get('context_window') or '').isdigit()
                        else None
                    ),
                )
            )
        if rows:
            return rows, source
    return [
        _model(
            'gpt-6-astra',
            'GPT-6 Astra',
            reasoning_levels=list(_ASTRA_REASONING_LEVELS),
            default_reasoning_level='low',
        ),
        _model(
            'gpt-5.6-sol',
            'GPT-5.6 SOL',
            reasoning_levels=['low', 'medium', 'high', 'xhigh', 'max', 'ultra'],
            default_reasoning_level='low',
        ),
        _model(
            'gpt-5.6-terra',
            'GPT-5.6 Terra',
            reasoning_levels=['low', 'medium', 'high', 'xhigh', 'max', 'ultra'],
            default_reasoning_level='medium',
        ),
        _model(
            'gpt-5.6-luna',
            'GPT-5.6 Luna',
            reasoning_levels=['low', 'medium', 'high', 'xhigh', 'max'],
            default_reasoning_level='medium',
        ),
        _model('gpt-5.5', 'GPT-5.5', reasoning_levels=['low', 'medium', 'high', 'xhigh']),
    ], 'ccb_catalog_fallback'


def _source_home_from_capability_environ(environ: dict[str, str]) -> Path | None:
    for name in ('CCB_SOURCE_HOME', 'HOME'):
        raw = str(environ.get(name) or '').strip()
        if raw:
            return Path(raw).expanduser()
    return None


def _pi_models_source_home(
    environ: dict[str, str],
    *,
    use_process_identity: bool,
) -> Path | None:
    if not use_process_identity:
        return _source_home_from_capability_environ(environ)
    try:
        return current_provider_source_home()
    except (OSError, RuntimeError, TypeError, ValueError):
        return None


def _pi_models(
    *,
    explicit_path: Path | None,
    source_home: Path | None,
) -> list[dict[str, object]]:
    path = (
        Path(explicit_path).expanduser()
        if explicit_path is not None
        else Path(source_home).expanduser() / '.pi' / 'agent' / 'models.json'
        if source_home is not None
        else None
    )
    if path is None:
        return []
    try:
        payload = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError, TypeError):
        return []
    providers = payload.get('providers') if isinstance(payload, dict) else None
    if not isinstance(providers, dict):
        return []
    rows: list[dict[str, object]] = []
    seen: set[str] = set()
    for raw_provider, provider_payload in providers.items():
        if not isinstance(raw_provider, str):
            continue
        provider = raw_provider.strip()
        if not provider or '/' in provider or not isinstance(provider_payload, dict):
            continue
        models = provider_payload.get('models')
        if not isinstance(models, list):
            continue
        for item in models:
            if not isinstance(item, dict):
                continue
            raw_model_id = item.get('id')
            if not isinstance(raw_model_id, str):
                continue
            model_id = raw_model_id.strip()
            if not model_id:
                continue
            qualified_id = f'{provider}/{model_id}'
            if qualified_id in seen:
                continue
            seen.add(qualified_id)
            rows.append(
                _model(
                    qualified_id,
                    qualified_id,
                    reasoning_levels=_pi_model_reasoning_levels(item),
                )
            )
    return rows


def _pi_model_reasoning_levels(model: dict[str, object]) -> list[str]:
    if model.get('reasoning') is not True:
        return []
    mapping = model.get('thinkingLevelMap', {})
    if not isinstance(mapping, dict):
        return []
    # Pi requires explicit mappings for extended levels; null disables a level.
    return [
        level
        for level in provider_thinking_levels('pi')
        if (
            (level not in mapping and level not in {'xhigh', 'max'})
            or isinstance(mapping.get(level), str)
        )
    ]


def _codex_models_cache_paths(
    environ: dict[str, str],
    *,
    project_root: Path | None,
    explicit_path: Path | None,
) -> list[tuple[Path, str]]:
    if explicit_path is not None:
        return [(Path(explicit_path), 'codex_cache_explicit')]

    candidates: list[tuple[Path, str]] = []
    configured_home = str(environ.get('CODEX_HOME') or '').strip()
    if configured_home:
        candidates.append((Path(configured_home).expanduser() / 'models_cache.json', 'codex_cache_env'))
    if project_root is not None:
        candidates.extend(
            (path, 'codex_cache_managed')
            for path in Path(project_root).glob(
                '.ccb/agents/*/provider-state/codex/home/models_cache.json'
            )
        )
    home = Path(str(environ.get('HOME') or Path.home())).expanduser()
    candidates.append((home / '.codex' / 'models_cache.json', 'codex_cache_home'))

    unique: dict[Path, str] = {}
    for path, source in candidates:
        resolved = path.resolve()
        if resolved.is_file():
            unique.setdefault(resolved, source)
    return sorted(
        unique.items(),
        key=lambda item: item[0].stat().st_mtime_ns,
        reverse=True,
    )


def _provider_cli_models(program: str, environ: dict[str, str]) -> list[str]:
    executable = shutil.which(program, path=environ.get('PATH'))
    if executable is None:
        return []
    try:
        result = subprocess.run(
            [executable, 'models'],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            encoding='utf-8',
            errors='replace',
            timeout=0.5,
            check=False,
            env=environ,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    if result.returncode != 0:
        return []
    return list(dict.fromkeys(line.strip() for line in result.stdout.splitlines() if '/' in line.strip()))


def _start_provider_cli_models_probe(environ: dict[str, str]) -> dict[str, object]:
    programs = ('opencode', 'mimo')
    results: dict[str, list[str] | None] = {program: None for program in programs}

    def probe(program: str) -> None:
        results[program] = _provider_cli_models(program, environ)

    workers = [
        threading.Thread(target=probe, args=(program,), daemon=True)
        for program in programs
    ]
    for worker in workers:
        worker.start()
    return {'programs': programs, 'results': results, 'workers': workers}


def _join_provider_cli_models_probe(
    state: dict[str, object],
    *,
    budget_s: float,
) -> tuple[dict[str, list[str]], bool]:
    programs = tuple(str(program) for program in state.get('programs', ()))
    results = state.get('results')
    workers = state.get('workers')
    if not isinstance(results, dict) or not isinstance(workers, list):
        return {program: [] for program in programs}, False
    if budget_s <= 0:
        return {program: list(results.get(program) or []) for program in programs}, False
    deadline = time.monotonic() + budget_s
    for worker in workers:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        worker.join(remaining)
    return (
        {
            program: list(results[program] or [])
            for program in programs
        },
        all(not worker.is_alive() for worker in workers),
    )


def _model(
    model_id: str,
    label: str,
    *,
    reasoning_levels: list[str] | None = None,
    default_reasoning_level: str | None = None,
    context_window_max_tokens: int | None = None,
) -> dict[str, object]:
    return {
        'id': model_id,
        'label': label,
        'reasoning_levels': list(reasoning_levels or []),
        'default_reasoning_level': default_reasoning_level,
        'context_window_max_tokens': context_window_max_tokens,
    }


def _handler_for(
    *,
    page: bytes,
    session_payload: bytes,
    capabilities_payload: Callable[[], bytes],
    config_path: Path,
    project_root: Path,
    path_layout,
    history_catalog: HistoryProjectCatalog,
    authorize_memory: Callable[[], HistoryProjectCatalog] | None,
    allocated_scan_action: Callable[[], dict[str, object]],
    memory_scan_action: Callable[[], dict[str, object]],
    residency_action: Callable[[str, str | None], dict[str, object]],
    bound_root: os.stat_result,
    token: str,
    last_activity: list[float],
):
    mutation_lock = threading.Lock()
    allocated_scan_lock = threading.Lock()
    memory_scan_lock = threading.Lock()
    class ConfigUiRequestHandler(BaseHTTPRequestHandler):
        server_version = 'CCBConfigUI/1'

        def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
            parsed = urlparse(self.path)
            if not self._authorized(parsed):
                self._send(HTTPStatus.FORBIDDEN, b'forbidden\n', 'text/plain; charset=utf-8')
                return
            last_activity[0] = time.monotonic()
            if parsed.path in {'/', '/index.html'}:
                self._send(HTTPStatus.OK, page, 'text/html; charset=utf-8')
                return
            if parsed.path == '/api/session':
                self._send(HTTPStatus.OK, session_payload, 'application/json; charset=utf-8')
                return
            if parsed.path == '/api/capabilities':
                self._send(HTTPStatus.OK, capabilities_payload(), 'application/json; charset=utf-8')
                return
            if parsed.path == '/api/theme':
                self._send_json(HTTPStatus.OK, theme_preference_payload())
                return
            if parsed.path == '/api/config':
                try:
                    payload = _config_payload(
                        config_path,
                        project_root=project_root,
                        include_editor=True,
                    )
                    payload['profiles'] = _profiles_payload(project_root)
                    payload['memory_scope'] = ('registered' if authorize_memory else
                                               'configured' if len(history_catalog.keys) > 1 else 'current')
                except (ConfigValidationError, TypeError, ValueError) as exc:
                    self._send_json(
                        HTTPStatus.UNPROCESSABLE_ENTITY,
                        {'status': 'error', 'error': str(exc)},
                    )
                else:
                    self._send_json(HTTPStatus.OK, payload)
                return
            if parsed.path == '/api/storage/allocated':
                try:
                    _reject_extra_query_params(parsed.query)
                except _ConfigUiHttpError as exc:
                    self._send_json(exc.status, {'status': 'error', 'error': exc.message})
                    return
                status, payload = _run_storage_operation(
                    (allocated_scan_lock,),
                    allocated_scan_action,
                    busy_message='allocated storage scan is already in progress',
                    invalid_fallback='invalid storage scope',
                    rejected_fallback='allocated storage scan rejected',
                    failure_message='allocated storage scan failed',
                )
                self._send_json(status, payload)
                return
            if parsed.path == '/api/resources/memory':
                try:
                    _reject_extra_query_params(parsed.query)
                except _ConfigUiHttpError as exc:
                    self._send_json(exc.status, {'status': 'error', 'error': exc.message})
                    return
                status, payload = _run_storage_operation(
                    (memory_scan_lock,),
                    memory_scan_action,
                    busy_message='memory scan is already in progress',
                    invalid_fallback='invalid memory scope',
                    rejected_fallback='memory scan rejected',
                    failure_message='memory scan failed',
                )
                self._send_json(status, payload)
                return
            if parsed.path == '/api/storage/summary':
                try:
                    _reject_extra_query_params(parsed.query)
                except _ConfigUiHttpError as exc:
                    self._send_json(exc.status, {'status': 'error', 'error': exc.message})
                    return
                status, payload = _run_storage_operation(
                    (allocated_scan_lock,),
                    lambda: _scan_storage_summary(project_root),
                    busy_message='storage scan is already in progress',
                    invalid_fallback='invalid storage scope',
                    rejected_fallback='storage scan rejected',
                    failure_message='storage scan failed',
                )
                self._send_json(status, payload)
                return
            if parsed.path == '/api/profile':
                profile_name = parse_qs(parsed.query).get('name', [''])[0]
                try:
                    profile_payload = _load_profile(profile_name, project_root=project_root)
                except _ConfigUiHttpError as exc:
                    self._send_json(exc.status, {'status': 'error', 'error': exc.message})
                else:
                    self._send_json(HTTPStatus.OK, profile_payload)
                return
            self._send(HTTPStatus.NOT_FOUND, b'not found\n', 'text/plain; charset=utf-8')

        def do_POST(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
            parsed = urlparse(self.path)
            if not self._authorized(parsed):
                self._send(HTTPStatus.FORBIDDEN, b'forbidden\n', 'text/plain; charset=utf-8')
                return
            last_activity[0] = time.monotonic()
            try:
                if parsed.path in _STRICT_POST_PATHS:
                    _reject_extra_query_params(parsed.query)
                    server_host, server_port = self.server.server_address[:2]
                    _validate_same_origin_post(
                        self.headers,
                        server_host=str(server_host),
                        server_port=int(server_port),
                    )
                    _require_json_content_type(self.headers)
                    if (self.headers.get('Transfer-Encoding') is not None
                            or len(self.headers.get_all('Content-Length', [])) != 1
                            or len(self.headers.get_all('Content-Type', [])) != 1):
                        raise _ConfigUiHttpError(HTTPStatus.BAD_REQUEST, 'invalid request headers')
                    if parsed.path == _RESIDENCY_PATH:
                        payload = self._read_json_body(max_bytes=_RESIDENCY_MAX_BODY_BYTES, strict=True)
                        status, result = _run_residency_request(
                            payload,
                            action=residency_action,
                            project_root=project_root,
                            bound_root=bound_root,
                        )
                        self._send_json(status, result)
                        return
                    if parsed.path == _MEMORY_PROJECTS_PATH:
                        from .memory_projects import sample_projects

                        payload = self._read_json_body(strict=True)
                        status, result = _run_storage_operation(
                            (memory_scan_lock,),
                            lambda: sample_projects(history_catalog, authorize_memory, payload),
                            busy_message='memory scan is already in progress', invalid_fallback='invalid memory scope',
                            rejected_fallback='memory scan rejected', failure_message='memory scan failed',
                        )
                        self._send_json(status, result)
                        return
                payload = self._read_json_body()
                if parsed.path == '/api/validate':
                    result = _validate_candidate(
                        payload,
                        config_path=config_path,
                        project_root=project_root,
                        path_layout=path_layout,
                    )
                    self._send_json(HTTPStatus.OK, result)
                    return
                if parsed.path == '/api/render':
                    result = _render_candidate_document(
                        payload,
                        config_path=config_path,
                        project_root=project_root,
                        path_layout=path_layout,
                    )
                    self._send_json(HTTPStatus.OK, result)
                    return
                if parsed.path == '/api/preview':
                    status, result = _preview_candidate(
                        payload,
                        config_path=config_path,
                        project_root=project_root,
                        path_layout=path_layout,
                    )
                    self._send_json(status, result)
                    return
                if parsed.path == '/api/apply':
                    status, result = _apply_candidate(
                        payload,
                        config_path=config_path,
                        project_root=project_root,
                        path_layout=path_layout,
                        mutation_lock=mutation_lock,
                    )
                    self._send_json(status, result)
                    return
                if parsed.path == '/api/profile':
                    with mutation_lock:
                        result = _save_profile(
                            payload,
                            project_root=project_root,
                            path_layout=path_layout,
                        )
                    self._send_json(HTTPStatus.OK, result)
                    return
                if parsed.path == '/api/theme':
                    with mutation_lock:
                        result = _save_ui_theme(payload)
                    self._send_json(HTTPStatus.OK, result)
                    return
                self._send(HTTPStatus.NOT_FOUND, b'not found\n', 'text/plain; charset=utf-8')
            except _ConfigUiHttpError as exc:
                self._send_json(exc.status, {'status': 'error', 'error': exc.message})
            except Exception as exc:
                if parsed.path in _STRICT_POST_PATHS:
                    self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {'status': 'error', 'error': 'error'})
                    return
                self._send_json(
                    HTTPStatus.INTERNAL_SERVER_ERROR,
                    {'status': 'error', 'error': f'config UI operation failed: {exc}'},
                )

        def log_message(self, _format: str, *_args: object) -> None:
            return

        def _authorized(self, parsed) -> bool:
            supplied_tokens = parse_qs(parsed.query, keep_blank_values=True).get('token')
            if not supplied_tokens or len(supplied_tokens) != 1:
                return False
            return secrets.compare_digest(
                supplied_tokens[0].encode('utf-8'),
                token.encode('utf-8'),
            )

        def _read_json_body(self, *, max_bytes: int = MAX_REQUEST_BODY_BYTES, strict: bool = False) -> dict[str, object]:
            raw_length = self.headers.get('Content-Length')
            try:
                length = int(raw_length or '')
            except ValueError as exc:
                raise _ConfigUiHttpError(HTTPStatus.BAD_REQUEST, 'valid Content-Length is required') from exc
            if length < 0:
                raise _ConfigUiHttpError(HTTPStatus.BAD_REQUEST, 'valid Content-Length is required')
            if length > max_bytes:
                raise _ConfigUiHttpError(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, 'request body is too large')
            try:
                payload = json.loads(self.rfile.read(length).decode('utf-8'),
                                     object_pairs_hook=_unique_json_object if strict else None)
            except (ValueError, RecursionError) as exc:
                raise _ConfigUiHttpError(HTTPStatus.BAD_REQUEST, 'request body must be UTF-8 JSON') from exc
            if not isinstance(payload, dict):
                raise _ConfigUiHttpError(HTTPStatus.BAD_REQUEST, 'request body must be a JSON object')
            return payload

        def _send_json(self, status: HTTPStatus, payload: dict[str, object]) -> None:
            self._send(
                status,
                json.dumps(payload, ensure_ascii=False).encode('utf-8'),
                'application/json; charset=utf-8',
            )

        def _send(self, status: HTTPStatus, body: bytes, content_type: str) -> None:
            self.send_response(int(status))
            self.send_header('Content-Type', content_type)
            self.send_header('Content-Length', str(len(body)))
            self.send_header('Cache-Control', 'no-store')
            self.send_header('X-Content-Type-Options', 'nosniff')
            self.send_header('Referrer-Policy', 'no-referrer')
            self.end_headers()
            self.wfile.write(body)

    return ConfigUiRequestHandler


class _ConfigUiHttpError(RuntimeError):
    def __init__(self, status: HTTPStatus, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


def _run_residency_request(
    payload: dict[str, object],
    *,
    action: Callable[[str, str | None], dict[str, object]],
    project_root: Path,
    bound_root: os.stat_result,
) -> tuple[HTTPStatus, dict[str, object]]:
    try:
        operation, agent = residency_request_parameters(payload)
    except ValueError as exc:
        raise _ConfigUiHttpError(HTTPStatus.BAD_REQUEST, 'invalid_request') from exc
    try:
        bound = project_root.lstat()
    except OSError:
        bound = None
    if bound is None or not os.path.samestat(bound_root, bound):
        return HTTPStatus.OK, _residency_blocked('project_binding_mismatch')
    try:
        result = sanitize_residency_payload(action(operation, agent))
    except ResidencyDaemonUnavailable as exc:
        return HTTPStatus.OK, _residency_blocked(exc.code)
    except ValueError as exc:
        return HTTPStatus.OK, _residency_blocked('invalid_response')
    return HTTPStatus.OK, result


def _residency_blocked(reason: str) -> dict[str, object]:
    return {'status': 'blocked', 'reason': reason, 'agents': []}


def _save_ui_theme(payload: dict[str, object]) -> dict[str, object]:
    value = payload.get('theme')
    if not isinstance(value, str) or not value.strip():
        raise _ConfigUiHttpError(
            HTTPStatus.BAD_REQUEST,
            'theme is required',
        )
    requested = value.strip().lower()
    available = set(theme_preference_payload()['available_themes'])
    if requested not in available:
        raise _ConfigUiHttpError(
            HTTPStatus.UNPROCESSABLE_ENTITY,
            f'unsupported theme: {value}',
        )
    try:
        result = set_theme_preference(requested)
    except ValueError as exc:
        raise _ConfigUiHttpError(
            HTTPStatus.UNPROCESSABLE_ENTITY,
            str(exc),
        ) from exc
    return {'status': 'ok', **result}


def _config_payload(
    config_path: Path,
    *,
    project_root: Path | None = None,
    include_editor: bool = False,
) -> dict[str, object]:
    if not config_path.is_file():
        payload: dict[str, object] = {
            'schema_version': 1,
            'exists': False,
            'path': str(config_path),
            'text': '',
            'digest': None,
        }
        if include_editor:
            assert project_root is not None
            # The built-in default as written: the implicit auto default needs no table and no
            # agent is pinned by the draft.
            default_text = render_config_document_text(
                parse_config_document_text(
                    render_default_project_config_text(),
                    path=config_path,
                    project_root=project_root,
                )
            )
            payload['text'] = default_text
            payload['editor'] = _editor_payload(
                default_text,
                config_path=config_path,
                project_root=project_root,
            )
        return payload
    raw = config_path.read_bytes()
    try:
        text = raw.decode('utf-8').replace('\r\n', '\n').replace('\r', '\n')
    except UnicodeDecodeError as exc:
        raise _ConfigUiHttpError(HTTPStatus.UNPROCESSABLE_ENTITY, 'ccb.config must be UTF-8') from exc
    payload: dict[str, object] = {
        'schema_version': 1,
        'exists': True,
        'path': str(config_path),
        'text': text,
        'digest': hashlib.sha256(raw).hexdigest(),
    }
    if include_editor:
        assert project_root is not None
        payload['editor'] = _editor_payload(
            text,
            config_path=config_path,
            project_root=project_root,
        )
    return payload


def _candidate_text(payload: dict[str, object]) -> str:
    text = payload.get('text')
    if not isinstance(text, str):
        raise _ConfigUiHttpError(HTTPStatus.BAD_REQUEST, 'text must be a string')
    if len(text.encode('utf-8')) > MAX_REQUEST_BODY_BYTES:
        raise _ConfigUiHttpError(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, 'config text is too large')
    return text


def _scan_allocated_storage(project_root: Path) -> dict[str, object]:
    from resource_usage.discovery import resolve_project
    from resource_usage.disk import scan_allocated

    resolved = resolve_project(project_root, str(project_root))
    return scan_allocated(resolved)


def _scan_project_memory(project_root: Path) -> dict[str, object]:
    from resource_usage.discovery import resolve_project
    from resource_usage.memory import scan_memory

    resolved = resolve_project(project_root, str(project_root))
    return scan_memory(resolved)


def _scan_storage_summary(project_root: Path) -> dict[str, object]:
    from storage.paths import PathLayout
    from storage_classification import summarize_storage_compact

    summary = summarize_storage_compact(PathLayout(project_root), entries_limit=0)
    return {'total_bytes': summary['total_bytes'], 'by_agent': summary['by_agent']}


def _unique_json_object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise _ConfigUiHttpError(HTTPStatus.BAD_REQUEST, 'duplicate JSON field')
    return result


def _validate_same_origin_post(
    headers,
    *,
    server_host: str,
    server_port: int,
) -> None:
    allowed_netlocs = {f'{server_host.lower()}:{server_port}'}
    if server_host.lower() == '127.0.0.1':
        allowed_netlocs.add(f'localhost:{server_port}')
    elif server_host.lower() == 'localhost':
        allowed_netlocs.add(f'127.0.0.1:{server_port}')

    host_header = (headers.get('Host') or '').strip().lower()
    if (host_header not in allowed_netlocs or len(headers.get_all('Host', [])) != 1
            or len(headers.get_all('Origin', [])) != 1):
        raise _ConfigUiHttpError(HTTPStatus.FORBIDDEN, 'invalid host header')

    sec_fetch_site = (headers.get('Sec-Fetch-Site') or '').strip().lower()
    if sec_fetch_site and sec_fetch_site not in {'same-origin', 'none'}:
        raise _ConfigUiHttpError(HTTPStatus.FORBIDDEN, 'cross-site request rejected')

    sec_fetch_mode = (headers.get('Sec-Fetch-Mode') or '').strip().lower()
    if sec_fetch_mode and sec_fetch_mode not in {'same-origin', 'cors'}:
        raise _ConfigUiHttpError(HTTPStatus.FORBIDDEN, 'cross-site request rejected')

    if headers.get('Origin', '').strip().lower() != f'http://{host_header}':
        raise _ConfigUiHttpError(HTTPStatus.FORBIDDEN, 'cross-origin request rejected')

    referer = (headers.get('Referer') or '').strip()
    if referer:
        parsed_referer = urlparse(referer)
        if (
            parsed_referer.scheme.lower() != 'http'
            or parsed_referer.netloc.lower() != host_header
        ):
            raise _ConfigUiHttpError(HTTPStatus.FORBIDDEN, 'cross-origin request rejected')


def _require_json_content_type(headers) -> None:
    raw = (headers.get('Content-Type') or '').strip()
    if not raw:
        raise _ConfigUiHttpError(
            HTTPStatus.UNSUPPORTED_MEDIA_TYPE,
            'Content-Type must be application/json',
        )
    media_type = raw.split(';', 1)[0].strip().lower()
    if media_type != 'application/json':
        raise _ConfigUiHttpError(
            HTTPStatus.UNSUPPORTED_MEDIA_TYPE,
            'Content-Type must be application/json',
        )


def _reject_extra_query_params(
    query: str,
    *,
    allowed: frozenset[str] = frozenset({'token'}),
) -> None:
    params = parse_qs(query, keep_blank_values=True)
    extra = [key for key in params if key not in allowed]
    if extra:
        raise _ConfigUiHttpError(HTTPStatus.BAD_REQUEST, 'unsupported query parameter')


def _storage_error_reason(
    exc: BaseException,
    *,
    allowed_codes: frozenset[str],
    fallback: str,
) -> str:
    code = str(exc).split(':', 1)[0].strip()
    if code in allowed_codes:
        return code
    return fallback


def _run_storage_operation(
    locks: tuple[threading.Lock, ...],
    operation: Callable[[], dict[str, object]],
    *,
    busy_message: str,
    invalid_fallback: str,
    rejected_fallback: str,
    failure_message: str,
) -> tuple[HTTPStatus, dict[str, object]]:
    acquired: list[threading.Lock] = []
    for lock in locks:
        if not lock.acquire(blocking=False):
            for held in reversed(acquired):
                held.release()
            return HTTPStatus.CONFLICT, {'status': 'error', 'error': busy_message}
        acquired.append(lock)
    try:
        result = operation()
        if not isinstance(result, dict):
            raise TypeError('storage operation did not return a JSON object')
    except ValueError as exc:
        return HTTPStatus.UNPROCESSABLE_ENTITY, {
            'status': 'error',
            'error': _storage_error_reason(
                exc,
                allowed_codes=_ALLOWED_STORAGE_VALUE_ERROR_CODES,
                fallback=invalid_fallback,
            ),
        }
    except RuntimeError as exc:
        return HTTPStatus.CONFLICT, {
            'status': 'error',
            'error': _storage_error_reason(
                exc,
                allowed_codes=_ALLOWED_STORAGE_RUNTIME_ERROR_CODES,
                fallback=rejected_fallback,
            ),
        }
    except Exception:  # noqa: BLE001 - HTTP boundary returns a sanitized failure
        return HTTPStatus.INTERNAL_SERVER_ERROR, {
            'status': 'error',
            'error': failure_message,
        }
    else:
        return HTTPStatus.OK, result
    finally:
        for held in reversed(acquired):
            held.release()


def _profile_name(value: object) -> str:
    name = str(value or '').strip()
    if not _PROFILE_NAME_PATTERN.fullmatch(name):
        raise _ConfigUiHttpError(
            HTTPStatus.BAD_REQUEST,
            'profile name must start with a letter and contain only letters, digits, dot, dash, or underscore',
        )
    return name


def _profile_path(project_root: Path, name: str) -> Path:
    return project_root / '.ccb' / 'config-profiles' / f'{name}.toml'


def _profiles_payload(project_root: Path) -> list[dict[str, object]]:
    root = project_root / '.ccb' / 'config-profiles'
    if not root.is_dir():
        return []
    return [
        {
            'name': path.stem,
            'path': str(path),
            'size_bytes': path.stat().st_size,
        }
        for path in sorted(root.glob('*.toml'))
        if _PROFILE_NAME_PATTERN.fullmatch(path.stem)
    ]


def _load_profile(name: object, *, project_root: Path) -> dict[str, object]:
    profile_name = _profile_name(name)
    path = _profile_path(project_root, profile_name)
    if not path.is_file():
        raise _ConfigUiHttpError(HTTPStatus.NOT_FOUND, f'config profile not found: {profile_name}')
    try:
        payload = _config_payload(path, project_root=project_root, include_editor=True)
    except (ConfigValidationError, TypeError, ValueError) as exc:
        raise _ConfigUiHttpError(HTTPStatus.UNPROCESSABLE_ENTITY, str(exc)) from exc
    payload.update(status='loaded', name=profile_name)
    return payload


def _save_profile(
    payload: dict[str, object],
    *,
    project_root: Path,
    path_layout,
) -> dict[str, object]:
    name = _profile_name(payload.get('name'))
    text = _candidate_text(payload)
    path = _profile_path(project_root, name)
    validation = _validate_candidate(
        {'text': text},
        config_path=path,
        project_root=project_root,
        path_layout=path_layout,
    )
    backup_path = _backup_config(path)
    atomic_write_text(path, text)
    saved = _config_payload(path)
    return {
        'status': 'saved',
        'name': name,
        'path': str(path),
        'digest': saved['digest'],
        'backup_path': str(backup_path) if backup_path is not None else None,
        'validation': validation,
        'profiles': _profiles_payload(project_root),
    }


def _validate_candidate(
    payload: dict[str, object],
    *,
    config_path: Path,
    project_root: Path,
    path_layout,
) -> dict[str, object]:
    text = _candidate_text(payload)
    try:
        document = parse_config_document_text(
            text,
            path=config_path,
            project_root=project_root,
        )
        config = _validate_document(
            document,
            config_path=config_path,
            project_root=project_root,
            path_layout=path_layout,
        )
    except (ConfigValidationError, ValueError) as exc:
        raise _ConfigUiHttpError(HTTPStatus.UNPROCESSABLE_ENTITY, str(exc)) from exc
    return {
        'status': 'valid',
        'version': 2,
        'agent_names': sorted(config.agents),
        'restart_bound_agents': list(_restart_bound_agent_names(config)),
        'default_agents': list(config.default_agents),
        'warnings': _candidate_warnings(text),
        'editor': _editor_payload(
            text,
            config_path=config_path,
            project_root=project_root,
        ),
    }


def _restart_bound_agent_names(config) -> tuple[str, ...]:
    names: list[str] = []
    for agent_name, spec in sorted(config.agents.items()):
        api = getattr(spec, 'api', None)
        profile = getattr(spec, 'provider_profile', None)
        # Keys inherited from the project residency default are not launch settings of the agent: a
        # mode or timing move is restart-bound through residency_restart_changes instead.
        env = spec.explicit_env() if getattr(spec, 'inherited_env_keys', ()) else dict(getattr(spec, 'env', {}) or {})
        if (
            str(getattr(api, 'key', '') or '').strip()
            or str(getattr(api, 'url', '') or '').strip()
            or getattr(spec, 'provider_command_template', None) is not None
            or getattr(spec, 'model', None) is not None
            or getattr(spec, 'thinking', None) is not None
            or bool(tuple(getattr(spec, 'startup_args', ()) or ()))
            or bool(env)
            or (profile is not None and profile != ProviderProfileSpec())
        ):
            names.append(str(agent_name))
    return tuple(names)


def _validate_document(
    document: dict[str, object],
    *,
    config_path: Path,
    project_root: Path,
    path_layout,
):
    config = validate_project_config(
        document,
        source_path=config_path,
        project_root=project_root,
    )
    if path_layout is not None:
        validate_provider_runtime_home_uniqueness(
            layout=path_layout,
            specs=config.agents.values(),
        )
    return config


def _render_candidate_document(
    payload: dict[str, object],
    *,
    config_path: Path,
    project_root: Path,
    path_layout,
) -> dict[str, object]:
    raw_document = payload.get('document')
    if not isinstance(raw_document, dict):
        raise _ConfigUiHttpError(HTTPStatus.BAD_REQUEST, 'document must be a JSON object')
    document = dict(raw_document)
    # A stale draft that still carries the retired minimum threshold must not render it back;
    # a table that named only that key is no table.
    residency = document.get('residency')
    if isinstance(residency, dict):
        table = residency_table_without_retired_threshold(residency)
        if table:
            document['residency'] = table
        else:
            document.pop('residency', None)
    try:
        _validate_document(
            document,
            config_path=config_path,
            project_root=project_root,
            path_layout=path_layout,
        )
        text = render_config_document_text(document)
        validation = _validate_candidate(
            {'text': text},
            config_path=config_path,
            project_root=project_root,
            path_layout=path_layout,
        )
    except (ConfigValidationError, TypeError, ValueError) as exc:
        raise _ConfigUiHttpError(HTTPStatus.UNPROCESSABLE_ENTITY, str(exc)) from exc
    return {
        'status': 'rendered',
        'text': text,
        'validation': validation,
        'editor': _editor_payload(
            text,
            config_path=config_path,
            project_root=project_root,
        ),
    }


def _editor_payload(
    text: str,
    *,
    config_path: Path,
    project_root: Path,
) -> dict[str, object]:
    raw_document = parse_config_document_text(
        text,
        path=config_path,
        project_root=project_root,
    )
    config = validate_project_config(
        raw_document,
        source_path=config_path,
        project_root=project_root,
    )
    canonical_text = render_project_config_text(replace(config, windows_explicit=True))
    canonical_document = parse_config_document_text(
        canonical_text,
        path=config_path,
        project_root=project_root,
    )
    if isinstance(raw_document.get('maintenance'), dict):
        canonical_document['maintenance'] = raw_document['maintenance']
    if isinstance(raw_document.get('config_ui'), dict):
        canonical_document['config_ui'] = raw_document['config_ui']
    # The table stays as written: a timing-only table keeps its implicit mode instead of gaining
    # an explicit default_mode, and a project without one stays without. The retired minimum
    # threshold is dropped even here, so a table the parser kept cannot reach a visual save.
    if isinstance(raw_document.get('residency'), dict):
        table = residency_table_without_retired_threshold(raw_document['residency'])
        if table:
            canonical_document['residency'] = table
    raw_ui = raw_document.get('ui')
    if isinstance(raw_ui, dict) and isinstance(raw_ui.get('sidebar'), dict):
        canonical_ui = canonical_document.setdefault('ui', {})
        if isinstance(canonical_ui, dict):
            canonical_sidebar = canonical_ui.setdefault('sidebar', {})
            if isinstance(canonical_sidebar, dict):
                canonical_sidebar.update(raw_ui['sidebar'])
    windows = []
    # Compact `cmd` is represented by ProjectConfig.cmd_enabled and may not
    # survive canonical window rendering as an explicit layout leaf.
    visual_supported = not config.cmd_enabled
    for name, layout_text in dict(canonical_document.get('windows') or {}).items():
        tree = _layout_record(parse_layout_spec(str(layout_text)))
        if any(item.get('name') == 'cmd' for item in _layout_leaf_records(tree)):
            visual_supported = False
        windows.append(
            {
                'name': str(name),
                'layout': str(layout_text),
                'tree': tree,
            }
        )
    return {
        'schema_version': 1,
        'source_shape': 'windows' if 'windows' in raw_document else 'compact',
        'comments_present': any('#' in line for line in text.splitlines()),
        'visual_supported': visual_supported,
        'unsupported_reason': None if visual_supported else 'cmd panes require Full TOML editing',
        'document': canonical_document,
        'entry_window': str(canonical_document.get('entry_window') or 'main'),
        'windows': windows,
        'rich_available': shutil.which('ccb-workbench') is not None,
        'residency': residency_editor_payload(config),
    }


def _layout_record(node) -> dict[str, object]:
    if node.kind == 'leaf':
        leaf = node.leaf
        assert leaf is not None
        return {
            'kind': 'leaf',
            'name': leaf.name,
            'provider': leaf.provider,
            'workspace_mode': 'worktree'
            if str(leaf.workspace_mode or '').strip() == 'worktree'
            else 'inplace',
            'percent': leaf.percent,
        }
    return {
        'kind': node.kind,
        'left': _layout_record(node.left),
        'right': _layout_record(node.right),
    }


def _layout_leaf_records(node: dict[str, object]) -> list[dict[str, object]]:
    if node.get('kind') == 'leaf':
        return [node]
    return [
        *_layout_leaf_records(dict(node.get('left') or {})),
        *_layout_leaf_records(dict(node.get('right') or {})),
    ]


def _candidate_warnings(text: str) -> list[str]:
    lowered = text.lower()
    if any(marker in lowered for marker in ('api_key =', 'apikey =', 'token =', 'secret =')):
        return ['candidate may contain an inline secret; prefer an environment-variable reference']
    return []


def _preview_candidate(
    payload: dict[str, object],
    *,
    config_path: Path,
    project_root: Path,
    path_layout,
) -> tuple[HTTPStatus, dict[str, object]]:
    text = _candidate_text(payload)
    if 'expected_digest' not in payload:
        raise _ConfigUiHttpError(HTTPStatus.BAD_REQUEST, 'expected_digest is required')
    expected_digest = payload.get('expected_digest')
    if expected_digest is not None and not isinstance(expected_digest, str):
        raise _ConfigUiHttpError(HTTPStatus.BAD_REQUEST, 'expected_digest must be a string or null')
    validation = _validate_candidate(
        {'text': text},
        config_path=config_path,
        project_root=project_root,
        path_layout=path_layout,
    )
    current = _config_payload(config_path)
    if current['digest'] != expected_digest:
        return HTTPStatus.CONFLICT, {
            'status': 'conflict',
            'error': 'ccb.config changed outside this editor; reload before previewing',
            'current_digest': current['digest'],
        }
    before = str(current.get('text') or '')
    diff = ''.join(
        difflib.unified_diff(
            before.splitlines(keepends=True),
            text.splitlines(keepends=True),
            fromfile='.ccb/ccb.config (active)',
            tofile='.ccb/ccb.config (candidate)',
        )
    )
    return HTTPStatus.OK, {
        'status': 'previewed',
        'changed': before != text,
        'diff': diff,
        'validation': validation,
        'digest': expected_digest,
    }


def _apply_candidate(
    payload: dict[str, object],
    *,
    config_path: Path,
    project_root: Path,
    path_layout,
    mutation_lock: threading.Lock,
) -> tuple[HTTPStatus, dict[str, object]]:
    text = _candidate_text(payload)
    if 'expected_digest' not in payload:
        raise _ConfigUiHttpError(HTTPStatus.BAD_REQUEST, 'expected_digest is required')
    expected_digest = payload.get('expected_digest')
    if expected_digest is not None and not isinstance(expected_digest, str):
        raise _ConfigUiHttpError(HTTPStatus.BAD_REQUEST, 'expected_digest must be a string or null')
    # Save-only: the panel never applies a saved config to a running project. Every
    # mode other than an explicit or implicit save is refused before any mutation,
    # including the former hot_reload; changes are read at the next manual
    # project stop/start, which the recorded restart intent below describes.
    if payload.get('mode', 'save') != 'save':
        raise _ConfigUiHttpError(HTTPStatus.BAD_REQUEST, 'mode must be save or omitted')
    validation = _validate_candidate(
        {'text': text},
        config_path=config_path,
        project_root=project_root,
        path_layout=path_layout,
    )
    candidate_config = _validate_document(
        parse_config_document_text(
            text,
            path=config_path,
            project_root=project_root,
        ),
        config_path=config_path,
        project_root=project_root,
        path_layout=path_layout,
    )

    with mutation_lock:
        current = _config_payload(config_path)
        if current['digest'] != expected_digest:
            return HTTPStatus.CONFLICT, {
                'status': 'conflict',
                'error': 'ccb.config changed outside this editor; reload the current config before saving',
                'current_digest': current['digest'],
            }
        changed = str(current.get('text') or '') != text
        current_config = _current_residency_config(config_path, current, project_root=project_root)
        residency_changed: tuple[str, ...] = ()
        if changed:
            # Refused before anything is written: retained sessions are bound to the exact agent
            # record that created them, so a moved record, mode or a dropped agent cannot restore them.
            suspects, to_worker, deleted, others = residency_switch_suspects(
                current_config, candidate_config, path_layout=path_layout,
            )
            blockers, doubt = residency_switch_blockers(
                suspects, path_layout=path_layout, to_worker=to_worker, deleted=deleted, others=others,
            )
            if doubt is not None:
                # Evidence could not be read, so nothing may be assumed absent: every moved or
                # dropped record is blocked, including the ordinary ones (an explicit worker mode
                # on a platform without workers moves the record while the effective mode stays).
                blockers = {
                    name: doubt
                    for name in (*suspects, *(deleted or ()), *(name for name, _deleted in others or ()))
                }
            if blockers:
                return HTTPStatus.CONFLICT, {
                    'status': 'blocked',
                    'error': 'residency_switch_unsafe',
                    'agents': sorted(blockers),
                    'reasons': blockers,
                    'detail': residency_switch_detail(blockers),
                }
            residency_changed = residency_restart_changes(current_config, candidate_config)
        backup_path = _backup_config(config_path) if changed else None
        if changed:
            atomic_write_text(config_path, text)
            saved = _config_payload(config_path)
        else:
            saved = current
        validation = _validate_candidate(
            {'text': str(saved['text'])},
            config_path=config_path,
            project_root=project_root,
            path_layout=path_layout,
        )
        result: dict[str, object] = {
            'status': 'saved',
            'saved': True,
            'changed': changed,
            'digest': saved['digest'],
            'backup_path': str(backup_path) if backup_path is not None else None,
            'validation': validation,
            'residency_changed_agents': list(residency_changed),
        }
        intent = (
            record_config_restart_intent(
                project_root,
                target_config_digest=str(saved['digest']),
                affected_agents=tuple(sorted(
                    set(validation.get('restart_bound_agents') or ()) | set(residency_changed)
                )),
                reason='active_config_saved',
                layout=path_layout,
            )
            if changed
            else None
        )
        result.update(
            restart_required=changed,
            restart_intent=intent.to_record() if changed else None,
        )
        return HTTPStatus.OK, result


def _current_residency_config(config_path: Path, current: dict[str, object], *, project_root: Path):
    """The config the project runs on today; ``None`` when it cannot be read and no switch may be assumed safe."""
    if not bool(current.get('exists')):
        from agents.config_loader import load_project_config

        try:
            return load_project_config(project_root).config
        except Exception:  # noqa: BLE001 - an unreadable effective config leaves every worker a suspect
            return None
    try:
        return _validate_document(
            parse_config_document_text(
                str(current.get('text') or ''),
                path=config_path,
                project_root=project_root,
            ),
            config_path=config_path,
            project_root=project_root,
            path_layout=None,
        )
    except (ConfigValidationError, TypeError, ValueError):
        return None


def _backup_config(config_path: Path) -> Path | None:
    if not config_path.is_file():
        return None
    backup_path = config_path.with_name(f'{config_path.name}.bak.{time.time_ns()}')
    shutil.copy2(config_path, backup_path)
    return backup_path


__all__ = [
    'ConfigUiHandle',
    'config_ui_asset_path',
    'config_ui_provider_capabilities',
    'open_config_ui_url',
    'prepare_config_ui',
]
