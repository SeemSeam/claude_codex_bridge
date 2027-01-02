from __future__ import annotations

import hashlib
import os
import shlex
import stat
import sys
from pathlib import Path

from provider_core.contracts import ProviderRuntimeLauncher
from provider_core.pathing import session_filename_for_agent
from provider_core.runtime_shared import provider_start_parts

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
from provider_backends.pi.session import (
    PI_RESTART_SESSION_MARKER,
    render_restart_command,
    resume_binding_for_launch,
)
from provider_backends.residency import policy

_PI_COMPLETION_SCHEMA_VERSION = 1
_PI_EXTENSION_FILENAME = "ccb-pi-completion.ts"


def build_runtime_launcher() -> ProviderRuntimeLauncher:
    config = _launch_config()
    return ProviderRuntimeLauncher(
        provider="pi",
        launch_mode="simple_tmux",
        prepare_launch_context=prepare_launch_context,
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
    run_cwd = Path(str(payload.get("workspace_path") or plan.workspace_path))
    session_dir = _pi_session_dir(payload)
    session_file = context.paths.ccb_dir / session_filename_for_agent("pi", spec.name)
    payload.update(
        resume_binding_for_launch(
            session_file,
            agent_name=spec.name,
            project_id=context.project.project_id,
            work_dir=run_cwd,
            session_dir=session_dir,
        )
    )
    payload["pi_session_dir"] = str(session_dir)
    if getattr(spec, 'native_residency', False):
        from ccbd.interactive_hibernation import record_path

        payload['pi_pane_project'] = context.project.project_id
        payload['pi_pane_lease'] = context.paths.ccbd_lease_path
        payload['pi_pane_record'] = record_path(context.paths, spec.name)
    return payload


def _has_session_control(parts: tuple[str, ...] | list[str]) -> bool:
    normalized = [str(part).strip() for part in parts]
    if any(part in _SESSION_CONTROL_FLAGS for part in normalized):
        return True
    return any(
        part.startswith(("--session=", "--session-id=", "--resume=", "--continue="))
        for part in normalized
    )


_SESSION_CONTROL_FLAGS = {
    "--continue",
    "--session",
    "--session-id",
    "--resume",
    "-c",
    "-r",
}


def _launch_config() -> NativeCliLaunchConfig:
    return NativeCliLaunchConfig(
        provider="pi",
        visible_args_builder=_pi_visible_args,
        visible_env_builder=_pi_visible_env,
        visible_path_env_names=(
            "PI_CODING_AGENT_DIR",
            "PI_CODING_AGENT_SESSION_DIR",
        ),
        visible_raw_env_names=(
            "PI_SKIP_VERSION_CHECK",
            "PI_TELEMETRY",
            "CCB_PI_COMPLETION_EVENTS",
            "CCB_PI_DISPATCH_EVENTS",
            "CCB_PI_RESIDENCY_SOCKET",
            "CCB_PI_EMPTY_JOURNAL",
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
        raise RuntimeError("pi launch requires prepared_state")
    launch_context = prepared_state
    launch_context["pi_restore_enabled"] = bool(command.restore)
    command_parts = (*provider_start_parts("pi"), *spec.startup_args)
    template_parts = _template_parts(getattr(spec, "provider_command_template", None))
    if _has_session_control((*command_parts, *template_parts)):
        launch_context["pi_resume_status"] = "explicit_session_control"
        launch_context["pi_explicit_session_control"] = True
    else:
        launch_context["pi_explicit_session_control"] = False
        if not command.restore:
            launch_context["pi_resume_status"] = "fresh_restore_disabled"
        elif launch_context.get("pi_resume_status") == "exact_session_ready":
            launch_context["pi_resume_status"] = "exact_session_selected"
    reserved = {'CCB_PI_RESIDENCY_SOCKET', 'CCB_PI_EMPTY_JOURNAL'} & spec.env.keys()
    if reserved:
        raise ValueError(f'{min(reserved)} is reserved for native pane residency')
    if (sys.platform == 'linux' and launch_context.get('ccb_backend_impl') == 'tmux'
            and command.restore and not launch_context['pi_explicit_session_control']
            and not spec.provider_command_template and policy.mode(spec) not in policy.WORKER_MODES):
        from provider_backends.pi.interactive_residency import control_socket
        from provider_backends.residency import pi_native

        launch_context['pi_residency_socket'] = str(control_socket(runtime_dir, launch_session_id))
        launch_context['pi_residency_extension'] = str(Path(pi_native.__file__).with_name('pi_native.ts'))
    _materialize_completion_extension(
        prepared_state,
        runtime_dir=runtime_dir,
        launch_session_id=launch_session_id,
    )
    if launch_context.get('pi_residency_socket') and launch_context.get('pi_pane_lease'):
        launch_context['pi_empty_journal'] = True
    command_template = build_native_start_cmd(
        config,
        command,
        spec,
        runtime_dir,
        launch_session_id,
        prepared_state=prepared_state,
    )
    if command_template.count(PI_RESTART_SESSION_MARKER) == 1:
        launch_context["pi_restart_start_cmd_template"] = command_template
    else:
        launch_context.pop("pi_restart_start_cmd_template", None)
    exact_args = ""
    if launch_context.get("pi_resume_status") == "exact_session_selected":
        resume_path = str(launch_context.get("pi_resume_session_path") or "").strip()
        if resume_path:
            exact_args = f"--session {shlex.quote(resume_path)}"
        else:
            launch_context["pi_resume_status"] = "fresh_native_session_path_missing"
    native_command = render_restart_command(
        command_template, exact_args=exact_args, native_residency=bool(launch_context.get('pi_residency_socket')),
    ) or command_template
    if launch_context.get('pi_residency_socket') and launch_context.get('pi_pane_lease'):
        from provider_backends.residency.pane_terminal import terminal_command

        launch_context['pi_pane_terminal'] = True
        return terminal_command(
            native_command, editor=launch_context['pi_residency_socket'], lease=launch_context['pi_pane_lease'],
            record=launch_context['pi_pane_record'], actor=spec.name, project=launch_context['pi_pane_project'],
            launch=launch_session_id,
        )
    return native_command


def _template_parts(template: object) -> tuple[str, ...]:
    raw = str(template or "").strip()
    if not raw:
        return ()
    try:
        return tuple(shlex.split(raw))
    except ValueError:
        return ()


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
    payload.pop("pi_session_id", None)
    payload.pop("pi_session_path", None)
    payload.update(
        {
            "pi_completion_schema_version": _PI_COMPLETION_SCHEMA_VERSION,
            "pi_completion_extension": str(prepared_state.get("pi_completion_extension") or ""),
            "pi_completion_event_log": str(prepared_state.get("pi_completion_event_log") or ""),
            "pi_dispatch_event_log": str(prepared_state.get("pi_dispatch_event_log") or ""),
            "pi_session_dir": str(prepared_state.get("pi_session_dir") or _pi_session_dir(prepared_state)),
            "pi_resume_status": str(prepared_state.get("pi_resume_status") or "fresh_no_binding"),
            "pi_explicit_session_control": bool(prepared_state.get("pi_explicit_session_control")),
            "pi_restore_enabled": prepared_state.get("pi_restore_enabled", True),
            "pi_restart_start_cmd_template": str(prepared_state.get("pi_restart_start_cmd_template") or ""),
        }
    )
    if payload["pi_resume_status"] == "exact_session_selected":
        payload.update(
            {
                "pi_session_id": str(prepared_state.get("pi_resume_session_id") or ""),
                "pi_session_path": str(prepared_state.get("pi_resume_session_path") or ""),
                "pi_session_work_dir_norm": str(prepared_state.get("pi_resume_session_work_dir_norm") or ""),
                "pi_session_bound_at": str(prepared_state.get("pi_resume_session_bound_at") or ""),
                "pi_session_binding_source": str(
                    prepared_state.get("pi_resume_binding_source") or "native_session_observation"
                ),
            }
        )
    if prepared_state.get('pi_residency_socket'):
        payload['pi_residency_socket'] = prepared_state['pi_residency_socket']
        if getattr(spec, 'native_residency', False):
            payload['pi_native_residency'] = True
        if prepared_state.get('pi_pane_terminal'):
            payload['pi_pane_terminal'] = True
    return payload


def _pi_visible_args(prepared_state: dict[str, object]) -> tuple[str, ...]:
    session_dir = _pi_session_dir(prepared_state)
    extension_path = _path_from_prepared(prepared_state, "pi_completion_extension")
    session_dir.mkdir(parents=True, exist_ok=True, mode=0o700 if prepared_state.get('pi_empty_journal') else 0o777)
    if prepared_state.get('pi_empty_journal'):
        info = session_dir.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or session_dir.resolve() != session_dir:
            raise ValueError('unsafe Pi session directory')
        if info.st_mode & 0o022:
            session_dir.chmod(stat.S_IMODE(info.st_mode) & ~0o022)
    args = (
        "--session-dir",
        str(session_dir),
        "--extension",
        str(extension_path),
        "--no-approve",
    )
    if extension := prepared_state.get('pi_residency_extension'):
        args = (*args, '--extension', str(extension))
    if not bool(prepared_state.get("pi_explicit_session_control")):
        return (*args, PI_RESTART_SESSION_MARKER)
    return args


def _pi_visible_env(prepared_state: dict[str, object]) -> dict[str, str]:
    home_dir = _path_from_prepared(prepared_state, "pi_home")
    session_dir = _pi_session_dir(prepared_state)
    completion_events = _path_from_prepared(
        prepared_state,
        "pi_completion_event_log",
    )
    dispatch_events = _path_from_prepared(prepared_state, "pi_dispatch_event_log")
    home_dir.mkdir(parents=True, exist_ok=True)
    session_dir.mkdir(parents=True, exist_ok=True)
    return {
        "PI_CODING_AGENT_DIR": str(home_dir),
        "PI_CODING_AGENT_SESSION_DIR": str(session_dir),
        "PI_SKIP_VERSION_CHECK": "1",
        "PI_TELEMETRY": "0",
        "CCB_PI_COMPLETION_EVENTS": str(completion_events),
        "CCB_PI_DISPATCH_EVENTS": str(dispatch_events),
        **({'CCB_PI_EMPTY_JOURNAL': '1'} if prepared_state.get('pi_empty_journal') else {}),
        **({'CCB_PI_RESIDENCY_SOCKET': str(prepared_state['pi_residency_socket'])}
           if prepared_state.get('pi_residency_socket') else {}),
    }


def _pi_session_dir(prepared_state: dict[str, object]) -> Path:
    state_dir = _path_from_prepared(prepared_state, "pi_state_dir")
    return state_dir / "sessions"


def _path_from_prepared(prepared_state: dict[str, object], key: str) -> Path:
    raw = str(prepared_state.get(key) or "").strip()
    if not raw:
        raise RuntimeError(f"pi launch requires {key} in prepared_state")
    return Path(raw).expanduser()


def _materialize_completion_extension(
    prepared_state: dict[str, object],
    *,
    runtime_dir: Path,
    launch_session_id: str,
) -> None:
    launch_id = str(launch_session_id or "").strip()
    if not launch_id:
        raise RuntimeError("pi launch requires a launch session id")
    completion_dir = runtime_dir / "completion"
    completion_dir.mkdir(parents=True, exist_ok=True)
    token = hashlib.sha256(launch_id.encode("utf-8", "replace")).hexdigest()[:16]
    extension_path = completion_dir / _PI_EXTENSION_FILENAME
    completion_events = completion_dir / f"pi-pane-{token}.events.jsonl"
    dispatch_events = completion_dir / f"pi-pane-{token}.dispatch.jsonl"

    source = _PI_COMPLETION_EXTENSION_SOURCE
    if prepared_state.get('pi_residency_socket'):
        # Upstream Pi reports agent_end and does not emit agent_settled.
        # Successful final responses have no retry continuation. Errors and
        # tool calls remain progress until a native terminal event proves them.
        end_event = '    appendEvent("agent_end", { assistant: latestAssistant });'
        source = source.replace(end_event, end_event + '''
    const endReason = latestAssistant?.stop_reason;
    if (activeReqId && (endReason === "stop" || endReason === "length") && !ctx.hasPendingMessages()) {
      appendEvent("agent_settled", { assistant: latestAssistant });
      activeReqId = "";
      latestAssistant = null;
    }''', 1)
    _write_owner_only(extension_path, source)
    _touch_owner_only(completion_events)
    _touch_owner_only(dispatch_events)
    prepared_state["pi_completion_schema_version"] = _PI_COMPLETION_SCHEMA_VERSION
    prepared_state["pi_completion_extension"] = str(extension_path)
    prepared_state["pi_completion_event_log"] = str(completion_events)
    prepared_state["pi_dispatch_event_log"] = str(dispatch_events)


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


_PI_COMPLETION_EXTENSION_SOURCE = r'''import { appendFileSync, readFileSync } from "node:fs";
import { createHash, randomUUID } from "node:crypto";

const schemaVersion = 1;
const eventPath = process.env.CCB_PI_COMPLETION_EVENTS || "";
const dispatchPath = process.env.CCB_PI_DISPATCH_EVENTS || "";
const actor = process.env.CCB_CALLER_ACTOR || "";
const launchSessionId = process.env.CCB_SESSION_ID || "";
const runtimeInstanceId = randomUUID();
const consumedDispatches = new Set<string>();
let mainSessionId = "";
let mainSessionFile = "";
let mainExtensionInstance: object | null = null;
const retiredExtensionInstances = new WeakSet<object>();
let activeReqId = "";
let latestAssistant: Record<string, unknown> | null = null;
let activePromptSha256 = "";
let activeAgentStarted = false;

function appendEvent(type: string, details: Record<string, unknown> = {}): void {
  if (!eventPath || !actor || !launchSessionId) return;
  const record = {
    schema_version: schemaVersion,
    type,
    actor,
    launch_session_id: launchSessionId,
    runtime_instance_id: runtimeInstanceId,
    timestamp: new Date().toISOString(),
    req_id: activeReqId,
    ...details,
  };
  try {
    appendFileSync(eventPath, JSON.stringify(record) + "\n", {
      encoding: "utf8",
      mode: 0o600,
    });
  } catch {
    // Completion instrumentation must never crash or mutate the Pi session.
  }
}

function promptHash(prompt: string): string {
  return createHash("sha256").update(prompt, "utf8").digest("hex");
}

function requestAnchor(prompt: string): string {
  const firstLine = String(prompt || "").split(/\r?\n/, 1)[0].trim();
  const match = /^CCB_REQ_ID:\s*(\S+)\s*$/.exec(firstLine);
  return match ? match[1] : "";
}

function dispatchAnchor(prompt: string): string {
  const secondLine = String(prompt || "").split(/\r?\n/, 2)[1] || "";
  const match = /^CCB_DISPATCH_ID:\s*([a-f0-9]{32})\s*$/.exec(secondLine.trim());
  return match ? match[1] : "";
}

function matchingDispatch(prompt: string): Record<string, unknown> | null {
  if (!dispatchPath) return null;
  let raw = "";
  try {
    raw = readFileSync(dispatchPath, "utf8");
  } catch {
    return null;
  }
  const digest = promptHash(prompt);
  const anchorReqId = requestAnchor(prompt);
  const anchorDispatchId = dispatchAnchor(prompt);
  const records: Record<string, unknown>[] = [];
  for (const line of raw.split(/\r?\n/)) {
    if (!line.trim()) continue;
    try {
      const value = JSON.parse(line);
      if (value && typeof value === "object") records.push(value);
    } catch {
      return null;
    }
  }
  for (let index = records.length - 1; index >= 0; index -= 1) {
    const record = records[index];
    const reqId = String(record.req_id || "");
    const dispatchId = String(record.dispatch_id || "");
    if (
      Number(record.schema_version) === schemaVersion &&
      String(record.actor || "") === actor &&
      String(record.launch_session_id || "") === launchSessionId &&
      String(record.runtime_instance_id || "") === runtimeInstanceId &&
      (
        String(record.prompt_sha256 || "") === digest ||
        (anchorReqId === reqId && anchorDispatchId === dispatchId)
      ) &&
      reqId &&
      dispatchId &&
      !consumedDispatches.has(dispatchId)
    ) {
      consumedDispatches.add(dispatchId);
      return record;
    }
  }
  return null;
}

function visibleText(content: unknown): string {
  if (typeof content === "string") return content;
  if (!Array.isArray(content)) return "";
  return content
    .filter((block) => block && typeof block === "object" && block.type === "text")
    .map((block) => String(block.text || ""))
    .join("");
}

function normalizeStopReason(value: unknown): string {
  return String(value || "")
    .trim()
    .replace(/([a-z0-9])([A-Z])/g, "$1_$2")
    .replace(/-/g, "_")
    .toLowerCase();
}

function normalizeAssistant(message: unknown): Record<string, unknown> | null {
  if (!message || typeof message !== "object") {
    return null;
  }
  const value = message as any;
  if (value.role !== "assistant") return null;
  return {
    text: visibleText(value.content),
    stop_reason: normalizeStopReason(value.stopReason || value.stop_reason),
    error: String(value.errorMessage || value.error_message || ""),
    response_id: String(value.responseId || value.id || ""),
    timestamp: value.timestamp || null,
  };
}

function rememberAssistant(message: unknown): void {
  const normalized = normalizeAssistant(message);
  if (normalized) latestAssistant = normalized;
}

function supersedeActiveRequest(
  supersededBy: string,
  inputSource: string,
  prompt: string = "",
): void {
  if (!activeReqId) return;
  const supersededReqId = activeReqId;
  appendEvent("request_superseded", {
    req_id: supersededReqId,
    superseded_by: supersededBy,
    input_source: inputSource,
    input_sha256: prompt ? promptHash(prompt) : "",
  });
  activeReqId = "";
  latestAssistant = null;
  activePromptSha256 = "";
  activeAgentStarted = false;
}

function bindDispatchedInput(prompt: string, source: string): boolean {
  const dispatch = matchingDispatch(prompt);
  if (!dispatch) return false;
  const dispatchReqId = String(dispatch.req_id || "");
  const anchorReqId = requestAnchor(prompt);
  if (activeReqId && activeReqId !== dispatchReqId) {
    appendEvent("request_superseded", {
      req_id: activeReqId,
      superseded_by: dispatchReqId,
      input_source: source,
    });
  }
  latestAssistant = null;
  activeReqId = dispatchReqId;
  activePromptSha256 = promptHash(prompt);
  activeAgentStarted = false;
  if (dispatchReqId && anchorReqId && dispatchReqId !== anchorReqId) {
    appendEvent("binding_error", {
      req_id: dispatchReqId,
      dispatch_req_id: dispatchReqId,
      anchor_req_id: anchorReqId,
    });
    activeReqId = "";
  }
  appendEvent("request_start", {
    req_id: activeReqId,
    anchor_req_id: anchorReqId,
    dispatch_matched: Boolean(dispatchReqId),
    input_source: source,
  });
  return true;
}

export default function ccbPiCompletion(pi: any): void {
  const extensionInstance = {};
  let foreignSession = false;

  const isParentSession = (ctx: any): boolean => {
    if (mainExtensionInstance !== extensionInstance || !mainSessionId) return false;
    const manager = ctx?.sessionManager;
    return (
      String(manager?.getSessionId?.() || "") === mainSessionId &&
      String(manager?.getSessionFile?.() || "") === mainSessionFile
    );
  };

  const acceptMainSession = (
    event: any, ctx: any, initial: boolean,
  ): "initial" | "current" | "replacement" | null => {
    if (foreignSession || retiredExtensionInstances.has(extensionInstance)) return null;
    const manager = ctx?.sessionManager;
    const sessionId = String(manager?.getSessionId?.() || "");
    const sessionFile = String(manager?.getSessionFile?.() || "");
    if (!sessionId) return null;
    const firstSession = !mainSessionId;
    const sameSession = sessionId === mainSessionId && sessionFile === mainSessionFile;
    const reason = String(event?.reason || "");
    const previousFile = String(event?.previousSessionFile || "");
    // Pi 1.2 reuses the cached module factory when it replaces a runtime.
    // Successful lifecycle events carry the outgoing session file. Child
    // startup and the child's own switches do not continue that main lineage.
    const replacement =
      ["new", "resume", "fork"].includes(reason) &&
      Boolean(mainSessionFile) && previousFile === mainSessionFile;
    if ((firstSession && !initial) || (!firstSession && !sameSession && !replacement)) {
      if (mainExtensionInstance !== extensionInstance) foreignSession = true;
      return null;
    }
    if (mainSessionId && !sameSession) {
      supersedeActiveRequest("session_switch:" + reason, "session_switch");
    }
    if (mainExtensionInstance && mainExtensionInstance !== extensionInstance) {
      retiredExtensionInstances.add(mainExtensionInstance);
    }
    mainExtensionInstance = extensionInstance;
    mainSessionId = sessionId;
    mainSessionFile = sessionFile;
    return firstSession ? "initial" : sameSession ? "current" : "replacement";
  };

  const announceMainSession = () => {
    appendEvent("extension_ready", {
      pi_session_id: mainSessionId,
      pi_session_path: mainSessionFile,
    });
  };
  pi.on("session_start", async (event: any, ctx: any) => {
    const transition = acceptMainSession(event, ctx, true);
    if (transition && transition !== "current") announceMainSession();
  });

  const observeNativeSession = (ctx: any) => {
    if (!isParentSession(ctx)) return;
    const manager = ctx?.sessionManager;
    appendEvent("native_session", {
      pi_session_id: String(manager?.getSessionId?.() || ""),
      pi_session_path: String(manager?.getSessionFile?.() || ""),
    });
  };
  pi.on("session_switch", async (event: any, ctx: any) => {
    const transition = acceptMainSession(event, ctx, false);
    if (!transition) return;
    if (transition !== "current") announceMainSession();
    observeNativeSession(ctx);
  });
  pi.on("input", async (event: any, ctx: any) => {
    if (!isParentSession(ctx)) return { action: "continue" };
    observeNativeSession(ctx);
    const prompt = String(event?.text || "");
    const source = String(event?.source || "unknown");
    if (bindDispatchedInput(prompt, source)) {
      return { action: "continue" };
    }
    return { action: "continue" };
  });

  pi.on("before_agent_start", async (event: any, ctx: any) => {
    if (!isParentSession(ctx)) {
      // A subagent turn must not detach the parent's active request; its
      // assistant output belongs to the task tool result, not a CCB reply.
      appendEvent("subagent_turn", { prompt_sha256: promptHash(String(event?.prompt || "")) });
      return;
    }
    const prompt = String(event?.prompt || "");
    if (activeReqId) {
      const anchorReqId = requestAnchor(prompt);
      const promptDigest = promptHash(prompt);
      if (
        !activeAgentStarted ||
        anchorReqId === activeReqId ||
        promptDigest === activePromptSha256
      ) {
        activeAgentStarted = true;
        return;
      }
      supersedeActiveRequest(
        "unmanaged_agent_turn",
        "before_agent_start",
        prompt,
      );
      return;
    }
    if (!bindDispatchedInput(prompt, "before_agent_start")) {
      const anchorReqId = requestAnchor(prompt);
      if (anchorReqId) {
        // A transformed legacy prompt must fail explicitly instead of
        // producing an unbound turn that leaves CCB running indefinitely.
        appendEvent("request_start", {
          req_id: "",
          anchor_req_id: anchorReqId,
          dispatch_matched: false,
          input_source: "before_agent_start",
        });
      }
    }
  });

  pi.on("agent_start", async (_event: any, ctx: any) => {
    if (!isParentSession(ctx)) return;
    if (activeReqId) activeAgentStarted = true;
    appendEvent("agent_start");
  });

  pi.on("message_end", async (event: any, ctx: any) => {
    if (!isParentSession(ctx)) return;
    rememberAssistant(event?.message);
    if (activeReqId && latestAssistant) {
      appendEvent("assistant_message", { assistant: latestAssistant });
    }
  });

  pi.on("turn_end", async (event: any, ctx: any) => {
    if (!isParentSession(ctx)) return;
    observeNativeSession(ctx);
    rememberAssistant(event?.message);
    appendEvent("turn_end", {
      turn_index: event?.turnIndex ?? null,
      assistant: latestAssistant,
      tool_result_count: Array.isArray(event?.toolResults)
        ? event.toolResults.length
        : 0,
    });
  });

  pi.on("tool_execution_start", async (event: any, ctx: any) => {
    if (!isParentSession(ctx)) return;
    appendEvent("tool_start", {
      tool_call_id: String(event?.toolCallId || ""),
      tool_name: String(event?.toolName || ""),
    });
  });

  pi.on("tool_execution_end", async (event: any, ctx: any) => {
    if (!isParentSession(ctx)) return;
    appendEvent("tool_end", {
      tool_call_id: String(event?.toolCallId || ""),
      tool_name: String(event?.toolName || ""),
      is_error: Boolean(event?.isError),
    });
  });

  pi.on("agent_end", async (event: any, ctx: any) => {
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
  });
}
'''


__all__ = ["build_runtime_launcher"]
