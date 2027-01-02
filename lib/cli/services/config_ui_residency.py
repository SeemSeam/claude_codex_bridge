"""Residency of the Config Control.

The editor shows the project's ``[residency]`` defaults and the mode each agent
effectively runs under; every save is checked against the worker sessions the
project still holds; and the memory panel reads, sleeps and wakes agents of the
running daemon through one project-scoped request.
"""
from __future__ import annotations

import json
import re
import stat
from dataclasses import replace
from pathlib import Path

from agents.models import AgentValidationError, normalize_agent_name
from agents.models_runtime.config_runtime.residency import ResidencyConfig
from provider_backends.residency import policy

RESIDENCY_RPC_OP = 'project_residency'
RESIDENCY_RPC_TIMEOUT_S = 10.0

_HIBERNATION_RECORD = 'hibernation.json'
_INTERACTIVE_HIBERNATION_RECORD = 'interactive-hibernation.json'
_SESSION_SUFFIX = '-session'
_UNPROVABLE_CODES = frozenset({'evidence_symlink', 'evidence_unprovable'})
_EVIDENCE_LABELS = {
    'launch_sidecar': 'a retained worker launch (sidecar)',
    'hibernation_record': 'a hibernated worker session',
    'residency_guard': 'a worker session guard',
    'evidence_symlink': 'a symlink where a session record is expected',
    'evidence_unprovable': 'session records that cannot be inspected',
    'ordinary_session': 'an ordinary pane session no daemon-managed launch owns',
}

_RESIDENCY_ACTIONS = frozenset({'status', 'sleep', 'wake'})
_AGENT_ACTIONS = frozenset({'sleep', 'wake'})
_PANEL_RESULTS = frozenset({'ok', 'accepted', 'blocked'})
_AGENT_RESULTS = frozenset({'ok', 'blocked'})
_AGENT_STATES = frozenset({
    'cold', 'waking', 'resident', 'quiescing', 'hibernated', 'blocked', 'unknown', 'always',
    'awaiting_user', 'wake_timeout', 'wake_failed', 'wake_blocked',
})
_MAX_PANEL_AGENTS = 512
_SAFE_CODE = re.compile(r'^[a-z][a-z0-9_]{0,63}$')
_SAFE_PROVIDER = re.compile(r'^[a-z][a-z0-9_-]{0,31}$')


class ResidencyDaemonUnavailable(RuntimeError):
    """The project daemon could not answer; ``code`` is the safe reason the panel shows."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def residency_section(config) -> dict[str, object] | None:
    """The project's ``[residency]`` table as the editor shows it; ``None`` when the project has none."""
    section = getattr(config, 'residency', None)
    return None if section is None else dict(section.to_record())


_RETIRED_MIN_RESIDENT_KEY = 'min_resident_s'


def residency_table_without_retired_threshold(table: dict[str, object]) -> dict[str, object]:
    """The table as written without the retired ``min_resident_s``; empty when it named only that key."""
    return {key: value for key, value in table.items() if key != _RETIRED_MIN_RESIDENT_KEY}


def effective_timing(section: dict[str, object] | None) -> tuple[int, int]:
    """The idle_s and probe_interval_s a worker keeps; the model defaults while the table is absent."""
    record = section if section is not None else ResidencyConfig().to_record()
    return int(record['idle_s']), int(record['probe_interval_s'])


def residency_mode_switches(current_config, candidate_config) -> tuple[str, ...]:
    """Agents whose effective residency mode the candidate moves.

    Without a readable current config every candidate worker counts as switched: the
    guard then only has to prove that no worker session of those agents is retained.
    """
    if current_config is None:
        return tuple(
            sorted(name for name, spec in candidate_config.agents.items() if policy.mode(spec) in policy.WORKER_MODES)
        )
    return tuple(
        sorted(
            name
            for name, spec in candidate_config.agents.items()
            if name in current_config.agents and policy.mode(current_config.agents[name]) != policy.mode(spec)
        )
    )


def residency_restart_changes(current_config, candidate_config) -> tuple[str, ...]:
    """Agents whose worker must be replaced: its mode moved, or the timing moved under a worker mode."""
    if current_config is None or candidate_config is None:
        return ()
    changed = set(residency_mode_switches(current_config, candidate_config))
    if effective_timing(residency_section(current_config)) != effective_timing(residency_section(candidate_config)):
        changed.update(
            name
            for name, spec in candidate_config.agents.items()
            if name in current_config.agents
            and (
                policy.mode(spec) in policy.WORKER_MODES
                or policy.mode(current_config.agents[name]) in policy.WORKER_MODES
            )
        )
    return tuple(sorted(changed))


def residency_editor_payload(config) -> dict[str, object]:
    """What the editor needs per agent: the effective mode, where it comes from, and why not a worker.

    A project without a ``[residency]`` table runs its eligible agents under the implicit ``auto``
    default: ``project`` stays ``None`` so the editor keeps the table absent, and the rows report
    what that default makes of each agent. The loader keeps ordinary Agents
    on their existing execution route. OMP can sleep on that route.
    """
    section = residency_section(config)
    project_default = str(section['default_mode']) if section is not None else policy.AUTO
    preserved = frozenset(str(name) for name in (getattr(config, 'residency_preserved', None) or ()))
    rows: list[dict[str, object]] = []
    for name, spec in config.agents.items():
        env = dict(spec.env or {})
        explicit = (
            policy.ENV_NAME in env and policy.ENV_NAME not in spec.inherited_env_keys
        ) or policy.LEGACY_OMP_ENV_NAME in env
        mode = policy.mode(spec)
        if explicit:
            source = 'explicit'
        elif mode != policy.ALWAYS and mode == project_default:
            source = 'inherited'
        else:
            source = 'default'
        reason = ''
        if project_default == policy.AUTO and getattr(spec, 'native_residency', False):
            mode, source, reason = policy.AUTO, 'inherited', 'interactive_auto'
        elif mode == policy.ALWAYS:
            if explicit:
                reason = policy.reason(spec)
            elif project_default in policy.WORKER_MODES:
                # The loader hands the project default only to eligible agents; ask the policy
                # about this one as if it had asked for that mode.
                reason = policy.reason(replace(spec, env={**env, policy.ENV_NAME: project_default}))
                if not reason and str(name) in preserved:
                    if project_default == policy.AUTO and spec.provider == 'omp':
                        mode, source = policy.AUTO, 'inherited'
                        reason = 'interactive_auto'
                    else:
                        reason = 'existing_session'
            if reason in {'', 'not_requested', policy.ALWAYS}:
                reason = ''
        rows.append({
            'name': str(name),
            'provider': str(spec.provider or '').strip().lower(),
            'mode': mode,
            'source': source,
            'reason': reason,
        })
    return {'project': section, 'agents': rows}


def residency_switch_suspects(
    current_config, candidate_config, *, path_layout=None,
) -> tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...] | None, tuple[tuple[str, bool], ...]]:
    """Agents whose save must be guarded: ``(changed, to_worker, deleted, others)``.

    ``changed`` keeps every agent whose effective mode moves, or whose whole launch record (the
    worker signature) moves while it is a worker before or after; ``to_worker`` those that leave an
    ordinary pane for a worker; ``deleted`` the dropped agents that were workers. ``others`` keeps
    ``(name, deleted)`` of ordinary agents whose record moves or that are dropped: they are guarded
    only where a valid layout holds retained worker evidence of them. Thresholds are not part of a
    record. Without a readable current config every candidate counts as changed and ``deleted`` is
    unknown. The implicit default and an explicit table of the same mode resolve to the same record,
    so moving between them switches nothing; an agent kept ordinary for an existing session is an
    ordinary pane, and an explicit default that makes it a worker is a hand-over like any other.
    """
    if current_config is None:
        workers = tuple(
            sorted(name for name, spec in candidate_config.agents.items() if policy.mode(spec) in policy.WORKER_MODES)
        )
        return tuple(sorted(candidate_config.agents)), workers, None, ()
    changed: list[str] = []
    to_worker: list[str] = []
    others: list[tuple[str, bool]] = []
    for name, spec in candidate_config.agents.items():
        current = current_config.agents.get(name)
        if current is None:
            continue
        before, after = policy.mode(current), policy.mode(spec)
        if before != after:
            if _retired_native_handoff(path_layout, current, spec, before, candidate_config):
                continue
            changed.append(name)
            if before == policy.ALWAYS and after in policy.WORKER_MODES:
                to_worker.append(name)
        elif policy.signature(current) != policy.signature(spec):
            if before in policy.WORKER_MODES or after in policy.WORKER_MODES:
                changed.append(name)
            else:
                others.append((name, False))
    changed.sort()
    deleted: list[str] = []
    for name in sorted(set(current_config.agents) - set(candidate_config.agents)):
        if policy.mode(current_config.agents[name]) in policy.WORKER_MODES:
            deleted.append(name)
        else:
            others.append((name, True))
    return tuple(changed), tuple(sorted(to_worker)), tuple(deleted), tuple(others)


def _retired_native_handoff(layout, current, candidate, current_mode, config) -> bool:
    """Allow the panel to select Auto for an unchanged Agent with a retired worker."""
    if (layout is None or current_mode not in policy.WORKER_MODES or not candidate.native_residency
            or (residency_section(config) or {}).get('default_mode') != policy.AUTO):
        return False
    if dict(current.to_record(), env=current.explicit_env()) != dict(
            candidate.to_record(), env=candidate.explicit_env()):
        return False

    from agents.models import AgentState
    from ccbd.interactive_hibernation_restart import STOPPED_UNBOUND
    from provider_backends.residency.worker_handoff import handoff_path
    from provider_core.pathing import session_filename_for_agent
    from terminal_runtime.retained_frame import read_record

    name, provider = current.name, current.provider
    try:
        retired = read_record(handoff_path(layout, name, provider))
        old = retired['binding']
        launch = read_record(layout.ccb_dir / session_filename_for_agent(provider, name))
        runtime = read_record(layout.agent_runtime_path(name))
        signature_key = 'omp_worker_signature' if provider == 'omp' else 'ccb_worker_signature'
        return (retired.get('schema_version') == 1 and old['actor'] == launch['agent_name'] == name
                and old['project_id'] == launch['ccb_project_id'] == layout.project_id
                and old['launch'] == launch['ccb_session_id']
                and old['signature'] == launch[signature_key] == policy.signature(current)
                and launch['provider'] == provider and launch.get('active') is not False
                and runtime.get('state') == AgentState.STOPPED.value and runtime.get('desired_state') == 'stopped'
                and not any(runtime.get(field) for field in STOPPED_UNBOUND))
    except (OSError, ValueError, KeyError, TypeError):
        return False


def residency_switch_blockers(
    changed: tuple[str, ...],
    *,
    path_layout,
    to_worker: tuple[str, ...] = (),
    deleted: tuple[str, ...] | None = (),
    others: tuple[tuple[str, bool], ...] = (),
) -> tuple[dict[str, str], str | None]:
    """Why the candidate must not be saved yet.

    A worker binds its native session to the exact agent record that launched it: a retained
    launch sidecar, hibernation record or residency guard means the next launch under another
    record could not restore that history, and a dropped agent would strand it. An ordinary pane
    session cannot be handed to a worker either. Ordinary edits are refused only when the layout
    proves retained worker evidence; without a layout anything that touches a worker is unprovable.
    Returns ``({agent: code}, None)``, or ``({}, code)`` with an unprovable code when the evidence
    cannot be read and nothing may be assumed absent.
    """
    if not changed and not deleted and not others:
        return {}, None
    if path_layout is None:
        return ({}, 'evidence_unprovable') if changed or deleted else ({}, None)
    sidecars, doubt = _retained_sidecar_agents(path_layout.ccb_dir)
    if doubt is not None:
        return {}, doubt
    if deleted is None:
        # Without a readable current config the dropped agents are unknown: any retained session
        # the candidate does not keep counts as stranded.
        deleted, doubt = _stranded_agents(path_layout, keep=changed, sidecars=sidecars)
        if doubt is not None:
            return {}, doubt
    blockers: dict[str, str] = {}
    for name in deleted or ():
        code = _agent_worker_evidence(path_layout, name, sidecars=sidecars)
        if code in _UNPROVABLE_CODES:
            return {}, code
        if code is not None:
            blockers[name] = f'deleted_{code}'
    for name in changed:
        code = _agent_worker_evidence(path_layout, name, sidecars=sidecars, ordinary_session=name in to_worker)
        if code in _UNPROVABLE_CODES:
            return {}, code
        if code is not None:
            blockers[name] = code
    for name, was_deleted in others:
        code = _agent_worker_evidence(path_layout, name, sidecars=sidecars)
        if code in _UNPROVABLE_CODES:
            return {}, code
        if code is not None:
            blockers[name] = f'deleted_{code}' if was_deleted else code
    return blockers, None


def residency_switch_detail(reasons: dict[str, str]) -> str:
    names = ', '.join(sorted(reasons))
    listed = '; '.join(f'{name}: {_evidence_label(code)}' for name, code in sorted(reasons.items()))
    if set(reasons.values()) & _UNPROVABLE_CODES:
        return (
            f'Not saved: the worker session records of {names} could not be inspected ({listed}), so this '
            'change cannot be proven safe. Check the project .ccb directory for symlinks and permissions, '
            'then apply the change again.'
        )
    return (
        f'Not saved: this change touches {names} while the project keeps a session of that agent ({listed}). '
        'The retained history is bound to the exact agent configuration that created it, so a launch under '
        'another mode or record could not restore it; a restart or a clean stop does not release it. Keep '
        'the current mode and settings of that agent, or configure a new agent for the new mode.'
    )


def _evidence_label(code: str) -> str:
    if not code.startswith('deleted_'):
        return _EVIDENCE_LABELS.get(code, code)
    return f'a deleted agent keeping {_EVIDENCE_LABELS.get(code[len("deleted_"):], code)}'


def residency_request_parameters(payload: dict[str, object]) -> tuple[str, str | None]:
    """``{action:'status'}`` or ``{action, agent}`` of the fixed current project; anything else is rejected."""
    action = payload.get('action')
    if not isinstance(action, str) or action not in _RESIDENCY_ACTIONS:
        raise ValueError('invalid_request')
    if set(payload) != ({'action'} if action == 'status' else {'action', 'agent'}):
        raise ValueError('invalid_request')
    if action == 'status':
        return action, None
    raw_agent = payload.get('agent')
    if not isinstance(raw_agent, str):
        raise ValueError('invalid_request')
    try:
        return action, normalize_agent_name(raw_agent)
    except AgentValidationError as exc:
        raise ValueError('invalid_request') from exc


def request_project_residency(context, action: str, agent: str | None) -> dict[str, object]:
    """Ask the project's running daemon; a daemon that is not mounted is never started."""
    from ccbd.socket_client import CcbdClientError

    from .daemon import CcbdServiceError, connect_current_mounted_daemon

    try:
        handle = connect_current_mounted_daemon(context)
    except CcbdServiceError as exc:
        raise ResidencyDaemonUnavailable(_daemon_error_code(str(exc), default='daemon_offline')) from exc
    except (OSError, RuntimeError, ValueError) as exc:
        raise ResidencyDaemonUnavailable('daemon_unreachable') from exc
    client = handle.client
    assert client is not None
    with_timeout = getattr(client, 'with_timeout', None)
    if callable(with_timeout):
        client = with_timeout(RESIDENCY_RPC_TIMEOUT_S)
    payload = {'action': action} if agent is None else {'action': action, 'agent': agent}
    try:
        raw = client.request(RESIDENCY_RPC_OP, payload)
    except CcbdClientError as exc:
        raise ResidencyDaemonUnavailable(_daemon_error_code(str(exc), default='daemon_unreachable')) from exc
    except OSError as exc:
        raise ResidencyDaemonUnavailable('daemon_unreachable') from exc
    if not isinstance(raw, dict):
        raise ValueError('invalid_response')
    return dict(raw)


def sanitize_residency_payload(raw: object) -> dict[str, object]:
    """The panel contract and nothing else: no identifier, path or free text of the daemon passes."""
    if not isinstance(raw, dict):
        raise ValueError('invalid_response')
    status = raw.get('status')
    if status not in _PANEL_RESULTS:
        raise ValueError('invalid_response')
    result: dict[str, object] = {'status': status, 'agents': []}
    reason = _safe_code(raw.get('reason'), _SAFE_CODE)
    if reason is not None:
        result['reason'] = reason
    rows = raw.get('agents')
    if not isinstance(rows, list) or len(rows) > _MAX_PANEL_AGENTS:
        raise ValueError('invalid_response')
    sanitized_rows = []
    for row in rows:
        sanitized = _sanitize_agent_row(row)
        if sanitized is not None:
            sanitized_rows.append(sanitized)
    if rows and not sanitized_rows:
        # A daemon that answered with rows but none of them is usable is not an empty project.
        raise ValueError('invalid_response')
    result['agents'] = sanitized_rows
    return result


def _daemon_error_code(message: str, *, default: str) -> str:
    """The panel's reason for a daemon failure; its text never reaches the browser."""
    lowered = message.strip().lower()
    if lowered.startswith('unknown op'):
        return 'daemon_unsupported'
    if 'timed out' in lowered or 'timeout' in lowered:
        return 'daemon_timeout'
    if 'socket_unreachable' in lowered or 'unavailable' in lowered:
        return 'daemon_unreachable'
    return default


def _safe_code(value: object, pattern: re.Pattern[str]) -> str | None:
    return value if isinstance(value, str) and pattern.fullmatch(value) else None


def _sanitize_agent_row(row: object) -> dict[str, object] | None:
    if not isinstance(row, dict):
        return None
    raw_name = row.get('name')
    if not isinstance(raw_name, str):
        return None
    try:
        name = normalize_agent_name(raw_name)
    except AgentValidationError:
        return None
    mode = row.get('mode')
    state = row.get('state')
    if mode not in policy.MODES or state not in _AGENT_STATES:
        return None
    provider = _safe_code(row.get('provider'), _SAFE_PROVIDER) or 'unknown'
    sanitized: dict[str, object] = {'name': name, 'provider': provider, 'mode': mode, 'state': state}
    if row.get('action') == 'wake' and state in {'blocked', 'hibernated', 'wake_failed'}:
        sanitized['action'] = 'wake'
    reason = _safe_code(row.get('reason'), _SAFE_CODE)
    if reason is not None:
        sanitized['reason'] = reason
    for field in ('pending', 'last_action'):
        value = row.get(field)
        if value in _AGENT_ACTIONS:
            sanitized[field] = value
    if row.get('last_result') in _AGENT_RESULTS:
        sanitized['last_result'] = row.get('last_result')
    return sanitized


def _retained_sidecar_agents(ccb_dir) -> tuple[frozenset[str], str | None]:
    """Agents a session sidecar in ``.ccb`` still names; ``(names, None)`` or ``(…, unprovable code)``."""
    try:
        info = Path(ccb_dir).lstat()
    except FileNotFoundError:
        return frozenset(), None
    except OSError:
        return frozenset(), 'evidence_unprovable'
    if stat.S_ISLNK(info.st_mode):
        return frozenset(), 'evidence_symlink'
    try:
        entries = sorted(Path(ccb_dir).iterdir())
    except OSError:
        return frozenset(), 'evidence_unprovable'
    names: set[str] = set()
    for entry in entries:
        if not (entry.name.startswith('.') and entry.name.endswith(_SESSION_SUFFIX)):
            continue
        try:
            info = entry.lstat()
        except OSError:
            return frozenset(), 'evidence_unprovable'
        if stat.S_ISLNK(info.st_mode):
            return frozenset(), 'evidence_symlink'
        try:
            data = json.loads(entry.read_bytes()) if stat.S_ISREG(info.st_mode) else None
        except (OSError, ValueError):
            data = None
        if not isinstance(data, dict):
            # A sidecar that cannot be read may still name the agent.
            return frozenset(), 'evidence_unprovable'
        if isinstance(data.get('agent_name'), str):
            names.add(data['agent_name'])
    return frozenset(names), None


def _agent_worker_evidence(
    path_layout, name: str, *, sidecars: frozenset[str], ordinary_session: bool = False,
) -> str | None:
    from ccbd.services.dispatcher_runtime.residency_runtime import managed

    if name in sidecars:
        return 'launch_sidecar'
    try:
        agents_info = Path(path_layout.agents_dir).lstat()
    except FileNotFoundError:
        return None
    except OSError:
        return 'evidence_unprovable'
    if stat.S_ISLNK(agents_info.st_mode):
        return 'evidence_symlink'
    agent_dir = Path(path_layout.agent_dir(name))
    try:
        agent_info = agent_dir.lstat()
    except FileNotFoundError:
        return None
    except OSError:
        return 'evidence_unprovable'
    if stat.S_ISLNK(agent_info.st_mode) or not stat.S_ISDIR(agent_info.st_mode):
        return 'evidence_symlink'
    for record in (_HIBERNATION_RECORD, _INTERACTIVE_HIBERNATION_RECORD):
        code = _retained_file(agent_dir / record, 'hibernation_record')
        if code is not None:
            return code
    state_root = agent_dir / 'provider-state'
    try:
        state_info = state_root.lstat()
    except FileNotFoundError:
        if ordinary_session:
            return _ordinary_session_evidence(path_layout, name)
        return None
    except OSError:
        return 'evidence_unprovable'
    if stat.S_ISLNK(state_info.st_mode) or not stat.S_ISDIR(state_info.st_mode):
        return 'evidence_symlink'
    try:
        states = sorted(state_root.iterdir())
    except OSError:
        return 'evidence_unprovable'
    for state in states:
        code = _retained_file(state / managed.GUARD_NAME, 'residency_guard')
        if code is not None:
            return code
    if ordinary_session:
        return _ordinary_session_evidence(path_layout, name)
    return None


def _ordinary_session_evidence(path_layout, name: str) -> str | None:
    """History of the ordinary agent a worker could not resume; only proven pristine metadata passes."""
    for path in (path_layout.agent_runtime_path(name), path_layout.agent_restore_path(name)):
        code = _retained_file(path, 'ordinary_session')
        if code is None:
            continue
        if code != 'ordinary_session':
            return code
        try:
            data = json.loads(path.read_bytes())
        except (OSError, ValueError):
            return 'evidence_unprovable'
        if not isinstance(data, dict) or any(value not in (None, '', False, [], {}) for value in data.values()):
            return 'ordinary_session'
    return None


def _stranded_agents(path_layout, *, keep, sidecars: frozenset[str]) -> tuple[tuple[str, ...], str | None]:
    """Agents with retained worker evidence that ``keep`` does not name; ``(names, None)`` or ``((), code)``."""
    try:
        entries = sorted(Path(path_layout.agents_dir).iterdir())
    except FileNotFoundError:
        return tuple(sorted(set(sidecars) - set(keep))), None
    except OSError:
        return (), 'evidence_unprovable'
    stranded = set(sidecars) - set(keep)
    for entry in entries:
        if entry.is_symlink():
            return (), 'evidence_symlink'
        try:
            code = _agent_worker_evidence(path_layout, entry.name, sidecars=sidecars)
        except AgentValidationError:
            continue
        if code in _UNPROVABLE_CODES:
            return (), code
        if code is not None and entry.name not in keep:
            stranded.add(entry.name)
    return tuple(sorted(stranded)), None


def _retained_file(path: Path, kind: str) -> str | None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    except OSError:
        return 'evidence_unprovable'
    return 'evidence_symlink' if stat.S_ISLNK(info.st_mode) else kind


__all__ = [
    'RESIDENCY_RPC_OP',
    'ResidencyDaemonUnavailable',
    'effective_timing',
    'request_project_residency',
    'residency_editor_payload',
    'residency_request_parameters',
    'residency_restart_changes',
    'residency_section',
    'residency_switch_blockers',
    'residency_switch_suspects',
    'residency_switch_detail',
    'residency_table_without_retired_threshold',
    'sanitize_residency_payload',
]
