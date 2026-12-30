"""Agents an implicit project ``auto`` leaves ordinary because the project already ran them that way.

Without a ``[residency]`` default every eligible Agent would become a worker the first time an
upgraded ``ccb`` loads the project, and a worker cannot resume the native session of an ordinary
pane. :func:`preserve_ordinary_agents` reads what the project's storage holds of each Agent the
default would move and names those with an ordinary past, so the loader keeps them ordinary.

What a worker persisted outranks that. A saved spec whose effective env ran a worker
(``AgentSpecStore`` writes the effective env), a hibernation record, a residency guard or a
session sidecar carrying worker keys all keep the Agent a worker whatever ordinary-looking files
lie beside them: a worker must never be downgraded to a fresh pane. Whether it may resume is
enforced downstream by its signature and guard; nothing here compares records.

The rest is decided the safe way: a saved ordinary spec, a runtime or restore record with
content, a sidecar without worker keys, and every record that cannot be inspected (a symlink
where a file is expected, an unreadable or malformed file) keep the Agent ordinary. Only a
project that holds nothing of the Agent leaves it to the default. Nothing is ever written.
"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
import errno
import json
import os
from pathlib import Path
import stat
import sys
from typing import Any

from agents.models import IMPLICIT_RESIDENCY, AgentSpec
from agents.models_runtime.config_runtime.residency import resolve_agent_residency
from provider_backends.residency import policy
from provider_backends.residency.worker_handoff import handoff_path
from storage.paths import PathLayout

# What a worker leaves in the Agent's directory: the daemon's record of a hibernated worker and
# the supervisor's guard under any Provider's state.
_HIBERNATION_RECORD = 'hibernation.json'
_RESIDENCY_GUARD = 'residency-guard.json'
# Session sidecar keys that only a worker launch writes; a record carrying any of them started one.
_WORKER_RECORD_KEYS = (
    'ccb_worker_socket', 'ccb_worker_signature', 'ccb_worker_mode', 'omp_worker_signature', 'omp_worker_mode',
)
_MAX_RECORD_BYTES = 256 * 1024
_OPEN_FLAGS = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0)

_MISSING, _OK, _DOUBT = 'missing', 'ok', 'doubt'


def apply_native_residency_history(project_root, agents, *, auto):
    """Keep a verified native launch on its route without changing the config text."""
    from provider_backends.residency.native_pane import PROVIDERS, WORKER_HANDOFF_PROVIDERS

    if (project_root is None or sys.platform != 'linux'
            or not any(spec.provider in PROVIDERS for spec in agents.values())):
        return agents
    from provider_core.pathing import session_filename_for_agent

    layout = PathLayout(project_root)
    result = dict(agents)
    for name, spec in agents.items():
        if (spec.provider not in PROVIDERS or spec.provider_command_template is not None
                or policy.requested(spec) not in (None, policy.AUTO)
                or policy._protected(spec)
                or spec.env.get(policy.LEGACY_OMP_ENV_NAME) not in (None, '1')):
            continue
        state, sidecar = _read_object(layout.ccb_dir / session_filename_for_agent(spec.provider, name))
        runtime_ref = sidecar.get('provider_runtime_backend_ref') if state is _OK else None
        reference_provider = runtime_ref.get('provider') if isinstance(runtime_ref, dict) else None
        same_agent = (state is _OK and sidecar.get('provider', reference_provider) == spec.provider
                      and sidecar.get('agent_name') == name
                      and sidecar.get('ccb_project_id') == layout.project_id and sidecar.get('ccb_session_id')
                      and sidecar.get('terminal') == 'tmux' and sidecar.get('active') is not False)
        ordinary = same_agent and not any(key in sidecar for key in _WORKER_RECORD_KEYS)
        if spec.provider == 'opencode' and state is _OK:
            from provider_backends.opencode.interactive_residency import terminal_supported

            if not terminal_supported(spec, sidecar):
                continue
        native = ordinary and sidecar.get(f'{spec.provider}_native_residency') is True
        if auto:
            native = (native or (spec.provider in WORKER_HANDOFF_PROVIDERS
                                 and _present(handoff_path(layout, name, spec.provider)) is not _MISSING)
                      or ordinary and _takes_default(spec)
                      or spec.provider == 'omp' and same_agent and _retired_omp_worker(layout, name, sidecar))
        if native:
            result[name] = replace(spec, native_residency=True)
    return result


def _retired_omp_worker(layout: PathLayout, name: str, launch: dict) -> bool:
    # Earlier releases discarded the sleep record on stop. The old launch's
    # native extension log can still attest which managed transcript to reopen.
    state, runtime = _read_object(layout.agent_runtime_path(name))
    launch_id, work_dir = launch.get('ccb_session_id'), launch.get('work_dir')
    if not (state is _OK and isinstance(work_dir, str) and Path(work_dir).is_absolute()
            and isinstance(launch_id, str) and launch.get('omp_worker_signature')
            and launch.get('omp_restore_enabled') is True and not launch.get('omp_explicit_session_control')
            and _present(layout.agent_dir(name) / _HIBERNATION_RECORD) is _MISSING
            and retired_omp_worker_stop(layout, name, launch, runtime)):
        return False
    from provider_backends.omp.session import pane_event_paths, resume_binding_for_launch
    from provider_core.pathing import session_filename_for_agent

    events, _ = pane_event_paths(layout.agent_provider_runtime_dir(name, 'omp'), launch_id)
    try:
        if launch.get('omp_completion_event_log') != str(events) or not stat.S_ISREG(events.lstat().st_mode):
            return False
    except OSError:
        return False

    binding = resume_binding_for_launch(
        layout.ccb_dir / session_filename_for_agent('omp', name),
        agent_name=name, project_id=layout.project_id, work_dir=Path(work_dir),
        session_dir=layout.agent_provider_state_dir(name, 'omp') / 'sessions',
    )
    return binding.get('omp_resume_status') == 'exact_session_ready'


def retired_omp_worker_stop(layout: PathLayout, name: str, launch: dict, runtime: dict) -> bool:
    if not (runtime.get('agent_name') == name and runtime.get('project_id') == layout.project_id
            and runtime.get('provider') == 'omp' and runtime.get('workspace_path') == launch.get('work_dir')):
        return False
    if runtime.get('state') == runtime.get('desired_state') == 'stopped':
        return not any(runtime.get(field) for field in ('pane_id', 'active_pane_id', 'runtime_ref', 'pid', 'runtime_pid'))
    # Some older daemons published one more heartbeat from the old generation
    # while stopping. Require both records of the successful project shutdown
    # to identify the old launch even when its runtime row still says mounted.
    if not (runtime.get('desired_state') == 'mounted' and runtime.get('pane_id') == launch.get('pane_id')
            and runtime.get('tmux_socket_path') == launch.get('tmux_socket_path')):
        return False
    ns_state, namespace = _read_object(layout.ccbd_state_path)
    report_state, report = _read_object(layout.ccbd_shutdown_report_path)
    if not (ns_state is _OK and report_state is _OK
            and namespace.get('project_id') == report.get('project_id') == layout.project_id
            and namespace.get('tmux_socket_path') == launch.get('tmux_socket_path')
            and namespace.get('last_destroy_reason') == report.get('trigger') == 'stop_all'
            and report.get('status') == 'ok' and report.get('forced') is False
            and isinstance(report.get('stopped_agents'), list) and name in report['stopped_agents']
            and isinstance(namespace.get('last_destroyed_at'), str) and isinstance(report.get('generated_at'), str)
            and namespace['last_destroyed_at'] >= report['generated_at']):
        return False

    from provider_core.pathing import session_filename_for_agent

    try:
        sidecar = layout.ccb_dir / session_filename_for_agent('omp', name)
        return sidecar.lstat().st_mtime_ns <= layout.ccbd_shutdown_report_path.lstat().st_mtime_ns
    except OSError:
        return False


def preserve_ordinary_agents(project_root: Path | None, agents: Mapping[str, AgentSpec]) -> tuple[str, ...]:
    """The names, sorted, of the Agents the implicit project ``auto`` must keep ordinary.

    ``agents`` maps normalized names to the loaded specs. They may already carry the project
    default in their env; whether the default applies is decided again from each Agent's explicit
    env, template and protection, so a default inherited earlier never counts for it. Without a
    root, or without an Agent the default would move, nothing is read.
    """
    candidates = sorted(name for name, spec in agents.items() if _takes_default(spec))
    if project_root is None or not candidates:
        return ()
    # Imported here: ``provider_core`` reaches the CLI, which reaches back into this package.
    from provider_core.pathing import session_filename_for_agent

    layout = PathLayout(project_root)
    agents_state = _directory_state(layout.agents_dir)
    return tuple(
        name for name in candidates
        if _was_ordinary(
            layout, name, layout.ccb_dir / session_filename_for_agent(agents[name].provider, name), agents_state,
        )
    )


def _takes_default(spec: AgentSpec) -> bool:
    """Whether the loader would hand the Agent the implicit ``auto``: nothing of its own names a
    mode, and its launch may run the worker.

    Decided from the explicit env alone. A default inherited earlier is dropped first, so a spec
    that changed since it got one (another role, mode, template or host) is judged as it is now.
    """
    bare = replace(spec, env=spec.explicit_env(), inherited_env_keys=(), implicit_residency=False)
    return resolve_agent_residency(bare, residency=IMPLICIT_RESIDENCY).inherited_env_keys == (policy.ENV_NAME,)


def _was_ordinary(layout: PathLayout, name: str, sidecar: Path, agents_state: str) -> bool:
    """Whether the project holds an ordinary past of the Agent, or cannot rule one out, and no
    worker launch of it.

    ``sidecar`` is the Agent's session sidecar in the project anchor. Records that cannot be
    inspected count as an ordinary past: a conversion nobody can prove safe is not made. The
    sidecar lies beside the runtime state, so it is read whatever became of the Agent's directory.
    """
    doubt = agents_state is _DOUBT
    ordinary = False
    worker = False
    if agents_state is _OK:
        agent_dir = layout.agent_dir(name)
        directory = _directory_state(agent_dir)
        if directory is _DOUBT:
            doubt = True
        elif directory is _OK:
            state, record = _read_object(layout.agent_spec_path(name))
            if state is _OK:
                worker = _ran_worker(record)
                ordinary = not worker
            else:
                doubt = state is _DOUBT
            if not worker:
                worker, doubt = _worker_records(agent_dir, doubt)
                if not worker and not ordinary and not doubt:
                    for path in (layout.agent_runtime_path(name), layout.agent_restore_path(name)):
                        state, record = _read_object(path)
                        if state is _OK and _names_a_session(record):
                            ordinary = True
                            break
                        doubt = doubt or state is _DOUBT
    if not worker:
        state, record = _read_object(sidecar)
        if state is _OK:
            if any(key in record for key in _WORKER_RECORD_KEYS):
                worker = True
            else:
                ordinary = True
        else:
            doubt = doubt or state is _DOUBT
    return not worker and (ordinary or doubt)


def _ran_worker(record: dict[str, Any]) -> bool:
    """Whether the effective env a saved spec ran is a worker's; anything else counts as ordinary."""
    env = record.get('env')
    if not isinstance(env, dict):
        return False
    mode = env.get(policy.ENV_NAME)
    wanted = mode.strip().lower() if isinstance(mode, str) else ''
    if wanted in policy.WORKER_MODES:
        return True
    return (
        not wanted
        and str(record.get('provider') or '').strip().lower() == policy.LEGACY_OMP_PROVIDER
        and env.get(policy.LEGACY_OMP_ENV_NAME) == '1'
    )


def _names_a_session(record: dict[str, Any]) -> bool:
    """Whether a runtime or restore record holds more than empty metadata."""
    return any(value not in (None, '', False, [], {}) for value in record.values())


def _worker_records(agent_dir: Path, doubt: bool) -> tuple[bool, bool]:
    """``(worker, doubt)``: whether a hibernation record or a residency guard of any Provider is kept.

    Only a worker puts either there, and the runtime keeps a record it cannot read, so anything
    at that path counts, whatever its form.
    """
    if _present(agent_dir / _HIBERNATION_RECORD) is _OK:
        return True, doubt
    states = agent_dir / 'provider-state'
    state = _directory_state(states)
    if state is _DOUBT:
        return False, True
    if state is _MISSING:
        return False, doubt
    try:
        entries = sorted(states.iterdir())
    except OSError:
        return False, True
    for entry in entries:
        if _directory_state(entry) is not _OK:
            return False, True
        guard = _present(entry / _RESIDENCY_GUARD)
        if guard is _OK:
            return True, doubt
        doubt = doubt or guard is _DOUBT
    return False, doubt


def _present(path: Path) -> str:
    """``ok`` when anything at all sits at ``path``; ``doubt`` for every error but a missing one."""
    try:
        path.lstat()
    except OSError as exc:
        return _MISSING if exc.errno == errno.ENOENT else _DOUBT
    return _OK


def _directory_state(path: Path) -> str:
    """``ok`` only for a real directory: one reached through a symlink is never trusted."""
    try:
        info = path.lstat()
    except OSError as exc:
        return _MISSING if exc.errno == errno.ENOENT else _DOUBT
    return _OK if stat.S_ISDIR(info.st_mode) else _DOUBT


def _read_object(path: Path) -> tuple[str, dict[str, Any] | None]:
    """``(state, payload)`` of the small JSON object at ``path``.

    ``missing`` when nothing is there. ``doubt`` for everything that is not a regular file of
    bounded size holding a JSON object: the file is opened without following a symlink and
    without blocking, so a symlink, a special file, an unreadable, oversized or malformed record
    is reported and never read.
    """
    try:
        handle = open(os.open(path, _OPEN_FLAGS), 'rb')
    except OSError as exc:
        return (_MISSING if exc.errno == errno.ENOENT else _DOUBT), None
    with handle:
        try:
            info = os.fstat(handle.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size > _MAX_RECORD_BYTES:
                return _DOUBT, None
            raw = handle.read(_MAX_RECORD_BYTES + 1)
            payload = json.loads(raw) if len(raw) <= _MAX_RECORD_BYTES else None
        except (OSError, ValueError, RecursionError):
            return _DOUBT, None
    return (_OK, payload) if isinstance(payload, dict) else (_DOUBT, None)


__all__ = ['apply_native_residency_history', 'preserve_ordinary_agents']
