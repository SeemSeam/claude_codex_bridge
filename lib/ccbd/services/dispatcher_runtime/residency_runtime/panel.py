"""What the residency panel shows for one agent, and the codes a caller may see.

Everything here reads cached slot state. Nothing probes a worker, reads a record or
schedules a run: the panel's status is a view of what the coordinator already knows.
"""
from __future__ import annotations

import re
from typing import Any

ALWAYS = 'always'
MANUAL_ACTIONS = frozenset({'sleep', 'wake'})
# A legacy worker's refused wake leaves it where it was, so a caller sees it as ``blocked``. A
# native opening's ``wake_blocked`` is a presentation of its own and is published as it is.
_RENAMED_STATES = {'wake_blocked': 'blocked'}
# A reason a caller may see: one short lowercase code, never a path, a pid or a message.
_CODE = re.compile(r'[a-z][a-z0-9_]{0,63}')


def safe_code(text: object) -> str | None:
    """``text`` when it is a code a caller may see, else None."""
    if isinstance(text, str) and _CODE.fullmatch(text):
        return text
    return None


def blocked_reason(exc: BaseException) -> str:
    """Why a manual operation was refused: the refusal's own code, or the error's class name."""
    from .workers import Blocked

    if isinstance(exc, Blocked):
        return safe_code(str(exc)) or type(exc).__name__
    return type(exc).__name__

def presented(worker) -> dict[str, Any]:
    """The cached state of ``worker`` as a caller sees it, read from memory alone."""
    from .interactive import InteractiveSlot

    summary = worker.summary
    if isinstance(worker, InteractiveSlot) or summary.get('residency_state') not in _RENAMED_STATES:
        return summary
    return {**summary, 'residency_state': _RENAMED_STATES[summary['residency_state']]}


def mode_of(spec) -> str:
    """The effective residency mode of one agent; one that cannot be read is reported as ``always``."""
    from provider_backends.residency import policy

    try:
        return policy.mode(spec)
    except Exception:
        return ALWAYS


def agent_payload(name: str, spec, slot, worker) -> dict[str, Any]:
    """One agent's row: its mode, the cached state of its worker (``always`` when it has none), its manual operations."""
    summary = presented(worker) if worker is not None else {'residency_state': ALWAYS}
    # Current evidence first; how the last manual operation was refused fills a state that carries no reason of its own.
    reason = safe_code(summary.get('residency_reason')) or (slot.last_reason if slot.last_result == 'blocked' else None)
    payload: dict[str, Any] = {
        'name': name,
        'provider': str(getattr(spec, 'provider', '') or ''),
        'mode': getattr(worker, 'panel_mode', None) or mode_of(spec),
        'state': summary['residency_state'],
    }
    if reason:
        payload['reason'] = reason
    if summary.get('residency_action') == 'wake':
        payload['action'] = 'wake'
    if slot.manual:
        payload['pending'] = slot.manual
    if slot.last_action:
        payload['last_action'] = slot.last_action
        payload['last_result'] = slot.last_result
    return payload


__all__ = ['ALWAYS', 'MANUAL_ACTIONS', 'agent_payload', 'blocked_reason', 'mode_of', 'presented', 'safe_code']
