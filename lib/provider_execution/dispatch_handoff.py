"""Durable evidence of whether a job's prompt crossed the provider handoff.

CCB hands a prompt to a provider once per attempt, yet the daemon can stop at
any point around that handoff: inside ``adapter.start``, or after the send but
before a receipt was persisted. The evidence is armed before the adapter call
that may dispatch (``intent``) and refreshed after it, so a restart can tell
apart three outcomes instead of guessing:

- ``unsent``                 proven: nothing was dispatched; a replay is safe
- ``sent`` / ``accepted``    the prompt left CCB (receipt pending / recorded)
- ``intent`` / ``unknown``   ambiguous: it may or may not have left

Ambiguous evidence never authorizes an automatic replay through restart,
repair, retry, or lease expiry. Nothing here makes delivery exactly-once; it
only refuses to claim it.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

INTENT = 'intent'
UNSENT = 'unsent'
SENT = 'sent'
ACCEPTED = 'accepted'
UNKNOWN = 'unknown'

AMBIGUOUS_STATES = frozenset({INTENT, UNKNOWN})
DISPATCHED_STATES = frozenset({SENT, ACCEPTED})
_STATES = frozenset({INTENT, UNSENT, SENT, ACCEPTED, UNKNOWN})

DIAGNOSTIC_KEY = 'dispatch_handoff'
REASON_KEY = 'dispatch_handoff_reason'

_ACCEPTED_DELIVERY_STATES = frozenset({'accepted'})
_DISPATCHED_DELIVERY_STATUSES = frozenset({'sent', 'accepted'})
_UNSENT_MODES = frozenset({'error', 'passive'})


@dataclass(frozen=True)
class DispatchHandoffEvidence:
    state: str
    updated_at: str
    reason: str = ''

    def __post_init__(self) -> None:
        if self.state not in _STATES:
            raise ValueError(f'unknown dispatch handoff state: {self.state}')

    @property
    def ambiguous(self) -> bool:
        return self.state in AMBIGUOUS_STATES

    @property
    def dispatched(self) -> bool:
        return self.state in DISPATCHED_STATES

    @property
    def replay_safe(self) -> bool:
        """Only proof of non-dispatch authorizes an automatic replay."""
        return self.state == UNSENT

    def to_record(self) -> dict[str, Any]:
        return {'state': self.state, 'updated_at': self.updated_at, 'reason': self.reason}

    @classmethod
    def from_record(cls, record: object) -> DispatchHandoffEvidence | None:
        if record is None:
            return None
        state = str(record.get('state') or '').strip() if isinstance(record, dict) else ''
        if state not in _STATES:
            return cls(state=UNKNOWN, updated_at='', reason='invalid_handoff_evidence')
        return cls(
            state=state,
            updated_at=str(record.get('updated_at') or ''),
            reason=str(record.get('reason') or ''),
        )

    def diagnostics(self) -> dict[str, Any]:
        # Intent is a write-ahead fact, not an observed delivery outcome.
        payload: dict[str, Any] = {DIAGNOSTIC_KEY: UNKNOWN if self.ambiguous else self.state}
        if self.ambiguous:
            payload.update(dispatch_handoff_evidence=self.state, automatic_retry=False, delivery_retryable=False)
        if self.reason:
            payload[REASON_KEY] = self.reason
        return payload


def handoff_state_for(runtime_state: object) -> str:
    """Classify a submission from the adapter's own dispatch markers.

    An explicit ``prompt_sent`` is authoritative. Adapters that dispatch inside
    ``start`` without tracking it left CCB by the time the submission exists,
    so an untracked active submission counts as dispatched: the conservative
    reading never authorizes a replay.
    """
    state = dict(runtime_state or {})  # type: ignore[arg-type]
    if state.get('draft_guard_send_unknown'):
        return UNKNOWN
    if 'prompt_sent' in state:
        if not state.get('prompt_sent'):
            return UNSENT
        return ACCEPTED if _accepted(state) else SENT
    if _accepted(state):
        return ACCEPTED
    if str(state.get('mode') or '').strip().lower() in _UNSENT_MODES:
        return UNSENT
    return SENT


def _accepted(state: dict[str, object]) -> bool:
    if state.get('anchor_seen') or state.get('anchor_emitted'):
        return True
    if str(state.get('delivery_state') or '').strip().lower() in _ACCEPTED_DELIVERY_STATES:
        return True
    if str(state.get('delivery_status') or '').strip().lower() in _DISPATCHED_DELIVERY_STATUSES:
        return True
    return bool(state.get('prompt_activated'))


def evidence_for(submission, *, now: str, reason: str = '') -> DispatchHandoffEvidence:
    return DispatchHandoffEvidence(
        state=handoff_state_for(getattr(submission, 'runtime_state', None)),
        updated_at=now,
        reason=reason,
    )


def handoff_evidence_of(persisted) -> DispatchHandoffEvidence:
    """Evidence of a persisted execution state.

    Records written before this evidence existed carry none; their submission
    markers still classify them, so no restart replays an untracked dispatch.
    """
    evidence = getattr(persisted, 'dispatch_handoff', None)
    if isinstance(evidence, DispatchHandoffEvidence):
        return evidence
    return evidence_for(persisted.submission, now=str(getattr(persisted, 'persisted_at', '') or ''), reason='derived')


def decision_handoff_state(value: object) -> str | None:
    """Handoff state recorded on a terminal decision (object or record dict)."""
    diagnostics = value.get('diagnostics') if isinstance(value, dict) else getattr(value, 'diagnostics', None)
    if not isinstance(diagnostics, dict):
        return None
    state = str(diagnostics.get(DIAGNOSTIC_KEY) or '').strip().lower()
    return state if state in _STATES else None


def is_ambiguous_handoff_decision(value: object) -> bool:
    return decision_handoff_state(value) in AMBIGUOUS_STATES


def handoff_unknown_reply(job, *, actor: str) -> str:
    """Caller-facing wording for a handoff whose outcome CCB cannot prove."""
    return (
        f'Delivery outcome for job {job.job_id} to {actor} \'{job.agent_name}\' is unknown: '
        f'CCB cannot prove whether the prompt reached {actor} \'{job.agent_name}\' before the interruption, '
        'so it was not resent automatically. The task may be running or already finished there. '
        f'Inspect agent \'{job.agent_name}\' before resending; resending blind may duplicate its side effects.'
    )


__all__ = [
    'ACCEPTED',
    'AMBIGUOUS_STATES',
    'DISPATCHED_STATES',
    'DIAGNOSTIC_KEY',
    'INTENT',
    'REASON_KEY',
    'SENT',
    'UNSENT',
    'UNKNOWN',
    'DispatchHandoffEvidence',
    'decision_handoff_state',
    'evidence_for',
    'handoff_evidence_of',
    'handoff_state_for',
    'handoff_unknown_reply',
    'is_ambiguous_handoff_decision',
]
