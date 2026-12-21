"""``project_residency``: the memory panel of the project this daemon serves.

The local control plane authenticates a caller only as whoever may reach the
project's control plane, the standing every project operator op grants, so the
op is held to the project's own Agents: a request names no project, path or
id, and a manual sleep or wake names one configured Agent. A status read is
from the residency coordinator's cache and touches no worker; a manual sleep
or wake is queued there and reported as ``pending`` until its run ends. While
one is pending the Agent takes no other (``busy``).

A malformed request is refused here, before the coordinator, and nothing of it
is echoed back.
"""
from __future__ import annotations

from agents.models import AgentValidationError, normalize_agent_name

STATUS = 'status'
MANUAL_ACTIONS = frozenset({'sleep', 'wake'})
# The Config Control refuses a longer list, so the daemon never sends one.
MAX_PANEL_AGENTS = 512


def build_project_residency_handler(dispatcher):
    def handle(payload: dict) -> dict:
        try:
            action, agent = _request(payload)
        except ValueError:
            return {'status': 'blocked', 'reason': 'invalid_request', 'agents': []}
        return _bounded(dispatcher._residency.panel(action, agent))

    return handle


def _request(payload: object) -> tuple[str, str | None]:
    """``(action, agent)`` of a well-formed request, or ``ValueError``."""
    if not isinstance(payload, dict):
        raise ValueError('request must be an object')
    action = payload.get('action')
    if action == STATUS:
        if set(payload) != {'action'}:
            raise ValueError('a status read carries nothing else')
        return STATUS, None
    if not isinstance(action, str) or action not in MANUAL_ACTIONS:
        raise ValueError('unknown action')
    if set(payload) != {'action', 'agent'}:
        raise ValueError('a manual action names exactly one agent')
    agent = payload.get('agent')
    if not isinstance(agent, str):
        raise ValueError('agent must be a name')
    try:
        return action, normalize_agent_name(agent)
    except AgentValidationError as exc:
        raise ValueError('agent must be a name') from exc


def _bounded(answer: dict) -> dict:
    rows = answer.get('agents')
    if isinstance(rows, list) and len(rows) > MAX_PANEL_AGENTS:
        return {**answer, 'agents': rows[:MAX_PANEL_AGENTS]}
    return answer


__all__ = ['MAX_PANEL_AGENTS', 'build_project_residency_handler']
