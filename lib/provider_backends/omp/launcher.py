from __future__ import annotations

import hashlib
import json
import math
import shlex
import stat
import os
import sys
from pathlib import Path
from .socket_paths import socket_temp_root
from .platform import collab_enabled

from provider_backends.native_cli_support import NativeCliLaunchConfig
from provider_backends.native_cli_support.launcher import (
    build_session_payload as build_native_session_payload,
)
from provider_backends.native_cli_support.launcher import (
    build_start_cmd as build_native_start_cmd,
)
from provider_backends.native_cli_support.launcher import (
    prepare_launch_context as prepare_native_launch_context,
)
from provider_backends.pi.launcher import _PI_COMPLETION_EXTENSION_SOURCE
from provider_backends.pi.launcher import _has_session_control, _template_parts
from provider_backends.omp.session import (
    OMP_RESTART_SESSION_MARKER, never_used, pane_event_paths, render_restart_command, resume_binding_for_launch,
)
from provider_core.contracts import ProviderRuntimeLauncher
from provider_core.pathing import session_filename_for_agent
from provider_backends.residency import policy
from provider_core.runtime_shared import provider_start_parts

_OMP_COMPLETION_SCHEMA_VERSION = 1
_OMP_EXTENSION_FILENAME = "ccb-omp-completion.ts"


def build_runtime_launcher() -> ProviderRuntimeLauncher:
    config = _launch_config()
    return ProviderRuntimeLauncher(
        provider="omp",
        launch_mode="simple_tmux",
        prepare_launch_context=lambda context, spec, plan, runtime_dir, prepared_state: (
            prepare_launch_context(
                context,
                spec,
                plan,
                Path(runtime_dir),
                prepared_state,
            )
        ),
        build_start_cmd=lambda command, spec, runtime_dir, launch_session_id, prepared_state=None: (
            _build_start_cmd(
                config,
                command,
                spec,
                Path(runtime_dir),
                launch_session_id,
                prepared_state=prepared_state,
            )
        ),
        build_session_payload=lambda context, spec, plan, runtime_dir, run_cwd, pane_id, pane_title_marker, start_cmd, launch_session_id, prepared_state: (
            _build_session_payload(
                config,
                context,
                spec,
                plan,
                Path(runtime_dir),
                Path(run_cwd),
                pane_id,
                pane_title_marker,
                start_cmd,
                launch_session_id,
                prepared_state,
            )
        ),
    )


def prepare_launch_context(
    context,
    spec,
    plan,
    runtime_dir: Path,
    prepared_state: dict[str, object],
) -> dict[str, object]:
    payload = prepare_native_launch_context(
        _launch_config(),
        context,
        spec,
        plan,
        runtime_dir,
        prepared_state,
    )
    payload["omp_session_dir"] = str(_omp_session_dir(payload))
    if policy.mode(spec) in policy.WORKER_MODES:
        payload['omp_worker_lease'] = str(context.paths.ccbd_lease_path)
    session_file = context.paths.ccb_dir / session_filename_for_agent("omp", spec.name)
    if getattr(spec, 'native_residency', False):
        from ccbd.interactive_hibernation import record_path
        from provider_backends.pane_log_support.session import read_session_json

        payload['omp_pane_project'] = context.project.project_id
        payload['omp_pane_lease'] = context.paths.ccbd_lease_path
        payload['omp_pane_record'] = record_path(context.paths, spec.name)
        payload['omp_replacing_worker'] = bool(read_session_json(session_file).get('omp_worker_signature'))
    payload.update(resume_binding_for_launch(
        session_file,
        agent_name=spec.name, project_id=context.project.project_id,
        work_dir=Path(str(payload.get("workspace_path") or plan.workspace_path)),
        session_dir=_omp_session_dir(payload),
    ))
    # Read before this launch writes its own sidecar: the Agent was never used when the project never
    # wrote one, or when the launch that wrote it started childless and observed no session.
    payload['omp_never_used'] = never_used(session_file, payload['omp_resume_status'])
    return payload


def _launch_config() -> NativeCliLaunchConfig:
    return NativeCliLaunchConfig(
        provider="omp",
        visible_args_builder=_omp_visible_args,
        visible_env_builder=_omp_visible_env,
        command_wrapper=_wrap_collab_command if collab_enabled() else None,
        visible_path_env_names=(
            "PI_CODING_AGENT_DIR",
            "PI_CODING_AGENT_SESSION_DIR",
        ),
        visible_raw_env_names=(
            "CCB_OMP_COMPLETION_EVENTS",
            "CCB_OMP_DISPATCH_EVENTS",
            "CCB_OMP_COMPOSER_SOCKET",
            "CCB_OMP_IDLE_GC_SECONDS",
        ),
    )


def _build_start_cmd(
    config: NativeCliLaunchConfig,
    command,
    spec,
    runtime_dir: Path,
    launch_session_id: str,
    *,
    prepared_state: dict[str, object] | None,
) -> str:
    if prepared_state is None:
        raise RuntimeError("omp launch requires prepared_state")
    explicit = _has_session_control((
        *provider_start_parts("omp"), *spec.startup_args,
        *_template_parts(getattr(spec, "provider_command_template", None)),
    ))
    prepared_state["omp_explicit_session_control"] = explicit
    prepared_state["omp_restore_enabled"] = bool(command.restore)
    if explicit:
        prepared_state["omp_resume_status"] = "explicit_session_control"
    elif not command.restore:
        prepared_state["omp_resume_status"] = "fresh_restore_disabled"
    elif prepared_state.get("omp_resume_status") == "exact_session_ready":
        prepared_state["omp_resume_status"] = "exact_session_selected"
    if prepared_state.get('omp_replacing_worker') and prepared_state['omp_resume_status'] != 'exact_session_selected':
        raise ValueError('native OMP migration requires the exact session binding of the retired worker')
    _materialize_completion_extension(
        prepared_state,
        runtime_dir=runtime_dir,
        launch_session_id=launch_session_id,
    )
    _materialize_terminal_overlay(prepared_state, runtime_dir, env=spec.env)
    if 'CCB_OMP_WORKER_NONCE' in spec.env:
        raise ValueError('CCB_OMP_WORKER_NONCE is reserved for the dedicated worker')
    from .worker import NEVER_USED, cold_fresh, enabled, signature
    residency = policy.mode(spec)
    # The legacy opt-in keeps its M5 launch checks on every Agent; an explicit
    # CCB_RESIDENCY on a protected Agent stays an ordinary pane.
    legacy = (not getattr(spec, 'native_residency', False)
              and policy.requested(spec) is None and spec.env.get('CCB_OMP_WORKER') == '1')
    if residency in policy.WORKER_MODES or legacy:
        overrides = any(arg.split('=', 1)[0] in ('--session-dir', '--no-session', '--mode', '--print', '-p', '--')
                        for arg in spec.startup_args)
        if (not enabled(spec) or explicit or overrides or spec.provider_command_template
                or provider_start_parts('omp') != ['omp'] or not prepared_state.get('omp_worker_lease')):
            raise ValueError('OMP worker requires a dedicated Linux OMP launch without session overrides')
        # A cold worker opens its first session for a queued task. That may be
        # the exact session the launch bound, or a fresh one only when the
        # launch proves that no native history is bound; never a blank session
        # over history that cannot be restored.
        status = prepared_state['omp_resume_status']
        if residency == policy.ONDEMAND and status != 'exact_session_selected' and not cold_fresh(status):
            raise ValueError('OMP ondemand worker requires an exact session binding or a launch without native history')
        # The project's implicit ``auto`` starts the same way for an Agent no launch ever used: a
        # session opened before the first task holds no durable history, and a pane that cannot be
        # settled cannot be killed. Only that launch goes childless, and its mode stays ``auto``.
        # Nobody asked for this ``auto``, so it never opens a fresh session over a record it cannot
        # read or that names another Agent, project or work dir: such a launch is refused, where the
        # M5 launch an Agent asked for itself keeps its eager fresh start. An exact session is resumed.
        if residency == policy.AUTO and getattr(spec, 'implicit_residency', False):
            if (status in NEVER_USED and prepared_state.get('omp_never_used') is True):
                prepared_state['omp_worker_cold'] = True
            elif status not in ('exact_session_selected', 'fresh_restore_disabled'):
                raise ValueError('OMP implicit auto worker requires an exact session binding or a never-used Agent')
        prepared_state['omp_worker_signature'] = signature(spec)
        prepared_state['omp_worker_mode'] = residency
    elif collab_enabled():
        _prepare_collab_binding(prepared_state, runtime_dir, launch_session_id, spec)
    # A long-lived tmux server may still have the previous launch's value.
    # Agent overrides already go through the native launcher's spec.env.
    key = "CCB_OMP_IDLE_GC_SECONDS"
    prepared_state.pop("omp_idle_gc_seconds", None)
    if key not in spec.env:
        value = os.getenv(key, "").strip()
        try:
            seconds = float(value)
        except ValueError:
            seconds = 300
        if math.isnan(seconds):
            seconds = 300
        delay = 0 if seconds <= 0 else min(max(seconds, 10), 86400)
        prepared_state["omp_idle_gc_seconds"] = str(delay).removesuffix(".0")
    template = build_native_start_cmd(
        config,
        command,
        spec,
        runtime_dir,
        launch_session_id,
        prepared_state=prepared_state,
    )
    if not prepared_state.get('omp_worker_signature') and 'export ' in template:
        template = 'unset CCB_OMP_WORKER_NONCE; ' + template
    if explicit:
        return template
    if template.count(OMP_RESTART_SESSION_MARKER) != 1:
        raise RuntimeError("omp restart command template must preserve session marker")
    prepared_state["omp_restart_start_cmd_template"] = template
    path = prepared_state.get("omp_resume_session_path") if prepared_state.get("omp_resume_status") == "exact_session_selected" else None
    native_command = render_restart_command(template, path)
    if (sys.platform == 'linux' and command.restore and prepared_state.get('ccb_backend_impl') == 'tmux'
            and prepared_state.get('omp_pane_lease') and prepared_state.get('omp_collab_socket')):
        from provider_backends.residency.pane_terminal import terminal_command

        prepared_state['omp_pane_terminal'] = True
        return terminal_command(
            native_command, editor=prepared_state['omp_collab_socket'], lease=prepared_state['omp_pane_lease'],
            record=prepared_state['omp_pane_record'], actor=spec.name, project=prepared_state['omp_pane_project'],
            launch=launch_session_id, omp_collab=True,
        )
    return native_command


def _build_session_payload(
    config: NativeCliLaunchConfig,
    context,
    spec,
    plan,
    runtime_dir: Path,
    run_cwd: Path,
    pane_id: str,
    pane_title_marker: str,
    start_cmd: str,
    launch_session_id: str,
    prepared_state: dict[str, object],
) -> dict[str, object]:
    payload = build_native_session_payload(
        config,
        context,
        spec,
        plan,
        runtime_dir,
        run_cwd,
        pane_id,
        pane_title_marker,
        start_cmd,
        launch_session_id,
        prepared_state,
    )
    payload.update(
        {
            "omp_completion_schema_version": _OMP_COMPLETION_SCHEMA_VERSION,
            "omp_draft_guard_version": 1,
            "omp_draft_guard_socket": str(prepared_state.get("omp_draft_guard_socket") or ""),
            "omp_completion_extension": str(
                prepared_state.get("omp_completion_extension") or ""
            ),
            "omp_completion_event_log": str(
                prepared_state.get("omp_completion_event_log") or ""
            ),
            "omp_dispatch_event_log": str(
                prepared_state.get("omp_dispatch_event_log") or ""
            ),
            "omp_session_dir": str(
                prepared_state.get("omp_session_dir")
                or _omp_session_dir(prepared_state)
            ),
        }
    )
    if prepared_state.get('omp_worker_signature'):
        payload['omp_worker_signature'] = prepared_state['omp_worker_signature']
        payload['omp_worker_mode'] = prepared_state['omp_worker_mode']
        if prepared_state.get('omp_worker_cold'):
            payload['omp_worker_cold'] = True  # started childless: the daemon alone opens the first session
    elif collab_enabled():
        payload.update(
            omp_collab_socket=str(prepared_state.get("omp_collab_socket") or ""),
            omp_collab_protocol_version=3,
        )
    # Native identity and CCB launch identity are different namespaces.
    payload.pop("omp_session_id", None)
    if getattr(spec, 'native_residency', False):
        payload['omp_native_residency'] = True
    if prepared_state.get('omp_pane_terminal'):
        payload['omp_pane_terminal'] = True
    for key in ("omp_resume_status", "omp_explicit_session_control", "omp_restore_enabled", "omp_restart_start_cmd_template"):
        payload[key] = prepared_state.get(key)
    if prepared_state.get("omp_resume_status") == "exact_session_selected":
        payload.update({
            "omp_session_id": prepared_state["omp_resume_session_id"],
            "omp_session_path": prepared_state["omp_resume_session_path"],
            "omp_session_binding_source": prepared_state.get("omp_resume_binding_source"),
        })
    return payload


def _prepare_collab_binding(prepared_state, runtime_dir, launch_session_id, spec) -> None:
    collab_dir = runtime_dir / "collab"
    collab_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(collab_dir, 0o700)
    token = hashlib.sha256(launch_session_id.encode()).hexdigest()[:16]
    socket_token = hashlib.sha256(f"{runtime_dir.resolve()}:{launch_session_id}".encode()).hexdigest()[:20]
    socket_dir = socket_temp_root() / f"ccb-omp-{os.getuid()}-{socket_token}"
    socket_dir.mkdir(mode=0o700, exist_ok=True)
    info = socket_dir.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise RuntimeError("unsafe OMP Collab socket directory")
    socket_path = socket_dir / "bridge.sock"
    overlay = collab_dir / f"omp-{token}.json"
    binding = collab_dir / f"omp-{token}.binding.json"
    prepared_state["omp_collab_socket"] = str(socket_path)
    prepared_state["omp_collab_overlay"] = str(overlay)
    prepared_state["omp_collab_binding"] = str(binding)
    _write_owner_only(binding, json.dumps({
        "actor": spec.name, "launch_session_id": launch_session_id,
        "cwd": str(prepared_state["workspace_path"]),
        "socket": str(socket_path), "overlay": str(overlay),
        "attempt_log": str(collab_dir / f"omp-{token}.attempts.jsonl"),
        "editor_socket": str(prepared_state["omp_draft_guard_socket"]),
        "registry_dir": str(Path(str(prepared_state["omp_home"])) / ".omp" / "run" / "collab-hosts"),
    }))


def _wrap_collab_command(command: str, prepared_state: dict[str, object]) -> str:
    if signature := prepared_state.get('omp_worker_signature'):
        from .worker import COLD_AUTO_FLAG, COLD_FLAG
        script = Path(__file__).with_name('worker.py').resolve()
        worker = [sys.executable, '-I', str(script), str(prepared_state['omp_worker_lease']), str(signature)]
        if prepared_state.get('omp_worker_cold'):
            worker.append(COLD_AUTO_FLAG)
        elif prepared_state['omp_worker_mode'] == policy.ONDEMAND:
            worker.append(COLD_FLAG)
        prefix = shlex.join(worker)
        return f'exec {prefix} {command}'
    supervisor = Path(__file__).with_name("collab_runtime.mjs").resolve()
    binding = _path_from_prepared(prepared_state, "omp_collab_binding")
    # Preserve the complete command, including quoted semicolons and templates.
    return f"bun {shlex.quote(str(supervisor))} {shlex.quote(str(binding))} -- /bin/sh -c {shlex.quote(command)}"


def _materialize_terminal_overlay(prepared_state: dict[str, object], runtime_dir: Path, *, env=None) -> None:
    config_dir = runtime_dir / "terminal"
    config_dir.mkdir(parents=True, exist_ok=True)
    overlay = config_dir / "omp-display.json"
    # Passthrough images can escape the pane on resize; rebuilding scrollback
    # keeps reflowed history without appending a second copy of the transcript.
    settings = {
        "terminal": {"showImages": False},
        "tui": {"resizeScrollback": "rebuild"},
    }
    # Only adjust the native host's idle timeout. Never enable sharing,
    # change its identity boundary, or close a transport from outside OMP.
    key = "CCB_OMP_MCP_IDLE_MINUTES"
    value = (env or {}).get(key, os.getenv(key, "")).strip()
    if value.isascii() and value.isdecimal() and len(value) <= 4 and 1 <= int(value) <= 1440:
        settings["mcp"] = {"idleStopMinutes": int(value)}
    _write_owner_only(overlay, json.dumps(settings) + "\n")
    prepared_state["omp_terminal_overlay"] = str(overlay)


def _omp_visible_args(prepared_state: dict[str, object]) -> tuple[str, ...]:
    session_dir = _omp_session_dir(prepared_state)
    extension_path = _path_from_prepared(
        prepared_state,
        "omp_completion_extension",
    )
    session_dir.mkdir(parents=True, exist_ok=True)
    args = (
        "--session-dir",
        str(session_dir),
        "--extension",
        str(extension_path),
        "--approval-mode",
        "yolo",
        "--config",
        str(_path_from_prepared(prepared_state, "omp_terminal_overlay")),
    )
    if collab_enabled() and not prepared_state.get('omp_worker_signature'):
        args = (*args, "--config", str(_path_from_prepared(prepared_state, "omp_collab_overlay")))
    if prepared_state.get("omp_explicit_session_control") is False:
        return (*args, OMP_RESTART_SESSION_MARKER)
    return args


def _omp_visible_env(prepared_state: dict[str, object]) -> dict[str, str]:
    agent_dir = _path_from_prepared(prepared_state, "omp_home") / ".omp" / "agent"
    session_dir = _omp_session_dir(prepared_state)
    completion_events = _path_from_prepared(
        prepared_state,
        "omp_completion_event_log",
    )
    dispatch_events = _path_from_prepared(
        prepared_state,
        "omp_dispatch_event_log",
    )
    agent_dir.mkdir(parents=True, exist_ok=True)
    session_dir.mkdir(parents=True, exist_ok=True)
    return {
        "PI_CODING_AGENT_DIR": str(agent_dir),
        "PI_CODING_AGENT_SESSION_DIR": str(session_dir),
        "CCB_OMP_COMPLETION_EVENTS": str(completion_events),
        "CCB_OMP_DISPATCH_EVENTS": str(dispatch_events),
        "CCB_OMP_COMPOSER_SOCKET": str(prepared_state.get("omp_draft_guard_socket") or ""),
        **({"CCB_OMP_IDLE_GC_SECONDS": str(prepared_state["omp_idle_gc_seconds"])}
           if "omp_idle_gc_seconds" in prepared_state else {}),
    }


def _omp_session_dir(prepared_state: dict[str, object]) -> Path:
    raw = str(prepared_state.get("omp_session_dir") or "").strip()
    if raw:
        return Path(raw).expanduser()
    return _path_from_prepared(prepared_state, "omp_state_dir") / "sessions"


def _path_from_prepared(prepared_state: dict[str, object], key: str) -> Path:
    raw = str(prepared_state.get(key) or "").strip()
    if not raw:
        raise RuntimeError(f"omp launch requires {key} in prepared_state")
    return Path(raw).expanduser()


def _materialize_completion_extension(
    prepared_state: dict[str, object],
    *,
    runtime_dir: Path,
    launch_session_id: str,
) -> None:
    launch_id = str(launch_session_id or "").strip()
    if not launch_id:
        raise RuntimeError("omp launch requires a launch session id")
    completion_events, dispatch_events = pane_event_paths(runtime_dir, launch_id)
    completion_events.parent.mkdir(parents=True, exist_ok=True)
    extension_path = completion_events.with_name(_OMP_EXTENSION_FILENAME)

    _write_owner_only(extension_path, _omp_completion_extension_source())
    _touch_owner_only(completion_events)
    _touch_owner_only(dispatch_events)
    prepared_state["omp_completion_schema_version"] = _OMP_COMPLETION_SCHEMA_VERSION
    prepared_state["omp_completion_extension"] = str(extension_path)
    prepared_state["omp_completion_event_log"] = str(completion_events)
    prepared_state["omp_dispatch_event_log"] = str(dispatch_events)
    socket_token = hashlib.sha256(str(completion_events.resolve()).encode()).hexdigest()[:24]
    prepared_state["omp_draft_guard_socket"] = str(
        socket_temp_root() / f"ccb-editor-{socket_token}.sock"
    )


def _write_owner_only(path: Path, content: str) -> None:
    current = ""
    try:
        current = path.read_text(encoding="utf-8")
    except OSError:
        pass
    if current != content:
        path.write_text(content, encoding="utf-8")
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def _touch_owner_only(path: Path) -> None:
    path.touch(exist_ok=True)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def _omp_completion_extension_source() -> str:
    source = (
        _PI_COMPLETION_EXTENSION_SOURCE.replace("CCB_PI_", "CCB_OMP_")
        .replace("ccbPiCompletion", "ccbOmpCompletion")
        .replace("pi_session_", "omp_session_")
    )
    old_agent_end = '''  pi.on("agent_end", async (event: any, ctx: any) => {
    if (!isParentSession(ctx)) return;
    if (Array.isArray(event?.messages)) {
      for (let index = event.messages.length - 1; index >= 0; index -= 1) {
        const candidate = normalizeAssistant(event.messages[index]);
        if (candidate) {
          latestAssistant = candidate;
          break;
        }
      }
    }
    appendEvent("agent_end", { assistant: latestAssistant });
  });

  pi.on("agent_settled", async (_event: any, ctx: any) => {
    if (!isParentSession(ctx)) return;
    appendEvent("agent_settled", { assistant: latestAssistant });
    activeReqId = "";
    latestAssistant = null;
  });'''
    new_agent_end = '''  pi.on("agent_end", async (event: any, ctx: any) => {
    if (!isParentSession(ctx)) return;
    if (Array.isArray(event?.messages)) {
      for (let index = event.messages.length - 1; index >= 0; index -= 1) {
        const candidate = normalizeAssistant(event.messages[index]);
        if (candidate) {
          latestAssistant = candidate;
          break;
        }
      }
    }
    const willContinue =
      event?.willContinue === true || latestAssistant?.stop_reason === "tool_use";
    appendEvent("agent_end", {
      assistant: latestAssistant,
      will_continue: willContinue,
    });
    if (!willContinue) {
      appendEvent("agent_settled", { assistant: latestAssistant });
      activeReqId = "";
      latestAssistant = null;
    }
  });'''
    if old_agent_end not in source:
        raise RuntimeError("Pi completion extension template changed unexpectedly")
    source = source.replace(old_agent_end, new_agent_end)
    # Observe interactive turns and switches too, not just CCB-managed asks.
    source = source.replace(
        '  pi.on("input", async (event: any) => {',
        '''  const observeNativeSession = (ctx: any) => {
    const manager = ctx?.sessionManager;
    appendEvent("native_session", {
      omp_session_id: String(manager?.getSessionId?.() || ""),
      omp_session_path: String(manager?.getSessionFile?.() || ""),
    });
  };
  pi.on("session_switch", async (_event: any, ctx: any) => {
    observeNativeSession(ctx);
  });
  pi.on("input", async (event: any, ctx: any) => {
    observeNativeSession(ctx);''',
    )
    source = source.replace(
        '  pi.on("turn_end", async (event: any) => {',
        '  pi.on("turn_end", async (event: any, ctx: any) => {\n    observeNativeSession(ctx);',
    )
    # A worker's keyboard is a person's. There a prompt that merely repeats a request
    # anchor never continues that request, binds none and fails nobody.
    for old, new in (
        ('''      if (
        !activeAgentStarted ||
        anchorReqId === activeReqId ||
        promptDigest === activePromptSha256''',
         '''      // OMP announces a run once, with the exact text that started it, and a worker
      // receives no typed dispatch: there an anchor alone never continues a request,
      // because a keyboard prompt that repeats it is a new, unmanaged turn.
      if (
        !activeAgentStarted ||
        (anchorReqId === activeReqId && !workerNonce) ||
        promptDigest === activePromptSha256'''),
        ('''      supersedeActiveRequest(
        "unmanaged_agent_turn",''',
         '''      // The task's run is over once another turn takes over the owner.
      residencyReleaseTask();
      supersedeActiveRequest(
        "unmanaged_agent_turn",'''),
        ('''      if (anchorReqId) {
        // A transformed legacy prompt must fail explicitly instead of
        // producing an unbound turn that leaves CCB running indefinitely.''',
         '''      // A transformed legacy prompt must fail explicitly instead of producing
      // an unbound turn that leaves CCB running indefinitely. An anchor-shaped
      // prompt on a worker is a human's: it binds nothing and fails nobody.
      if (anchorReqId && !workerNonce) {'''),
    ):
        if source.count(old) != 1:
            raise RuntimeError("Pi completion extension template changed unexpectedly")
        source = source.replace(old, new)
    from .composer_bridge import BRIDGE, IMPORTS
    return IMPORTS + source.replace(
        'export default function ccbOmpCompletion(pi: any): void {',
        'export default function ccbOmpCompletion(pi: any): void {' + BRIDGE,
    )


__all__ = ["build_runtime_launcher", "prepare_launch_context"]
