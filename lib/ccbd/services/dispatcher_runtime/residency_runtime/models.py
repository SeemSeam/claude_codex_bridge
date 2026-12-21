from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Any

OBSERVE_ONLY_MODE = 'observe-only'
ACTIVATING_MODE = 'activating'

HEAD_EVENT = 'event'
HEAD_REQUEST = 'task_request'
HEAD_REPLY = 'task_reply'
HEAD_CONTINUATION = 'continuation'
HEAD_JOB = 'job'


class ResidencyReason(str, Enum):
    """Why an agent's residency observation looks the way it does."""

    PENDING = 'pending'
    IDLE = 'idle'
    ACTIVE_JOB = 'active_job'
    REQUEST_QUEUED = 'request_queued'
    CONTINUATION_QUEUED = 'continuation_queued'
    REPLY_DELIVERY_PENDING = 'reply_delivery_pending'
    REPLY_UNMATERIALIZED = 'reply_unmaterialized'
    CONTINUATION_DUE = 'continuation_due'
    JOB_WITHOUT_EVENT = 'job_without_event'
    EVENT_PENDING = 'event_pending'
    JOB_CANCELLED = 'job_cancelled'
    AGENT_DISABLED = 'agent_disabled'
    AGENT_STOPPED = 'agent_stopped'
    DRAINING = 'draining'
    LIFECYCLE_STOPPING = 'lifecycle_stopping'
    LIFECYCLE_UNKNOWN = 'lifecycle_unknown'
    UNKNOWN_AGENT = 'unknown_agent'
    BUDGET_WAIT = 'budget_wait'
    ACTIVATION_FAILED = 'activation_failed'
    SCAN_ERROR = 'scan_error'


# Reasons whose head is real pending demand for the agent.
DEMAND_REASONS = frozenset(
    {
        ResidencyReason.REQUEST_QUEUED,
        ResidencyReason.CONTINUATION_QUEUED,
        ResidencyReason.REPLY_DELIVERY_PENDING,
        ResidencyReason.REPLY_UNMATERIALIZED,
        ResidencyReason.CONTINUATION_DUE,
        ResidencyReason.JOB_WITHOUT_EVENT,
        ResidencyReason.EVENT_PENDING,
    }
)


def _text(value: object) -> str:
    return str(getattr(value, 'value', value) or '')


@dataclass(frozen=True)
class ResidencyHead:
    """The first piece of work that owes the agent its residency."""

    kind: str
    reason: ResidencyReason
    inbound_event_id: str | None = None
    event_type: str | None = None
    status: str | None = None
    message_id: str | None = None
    attempt_id: str | None = None
    job_id: str | None = None
    reply_id: str | None = None
    edge_id: str | None = None
    materialized: bool | None = None
    position: int = 1

    @property
    def fingerprint(self) -> tuple[object, ...]:
        return (self.kind, self.job_id, self.inbound_event_id, self.edge_id)

    def to_payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            'kind': self.kind,
            'reason': _text(self.reason),
            'position': self.position,
        }
        for key in (
            'inbound_event_id',
            'event_type',
            'status',
            'message_id',
            'attempt_id',
            'job_id',
            'reply_id',
            'edge_id',
        ):
            value = _text(getattr(self, key))
            if value:
                payload[key] = value
        if self.materialized is not None:
            payload['materialized'] = self.materialized
        return payload


@dataclass(frozen=True)
class ResidencyObservation:
    """Last evaluation of one agent. Observation only: it never changes runtime state."""

    agent_name: str
    reason: ResidencyReason
    demand: bool | None
    actionable: bool
    head: ResidencyHead | None
    busy: bool
    observed_at: str | None
    generation: int
    attempts: int
    mode: str
    pending_count: int = 0
    stale_heads: int = 0
    summary_drift: bool = False
    next_attempt_in_s: float | None = None
    detail: str | None = None

    @classmethod
    def pending(cls, agent_name: str, *, mode: str) -> 'ResidencyObservation':
        return cls(
            agent_name=agent_name,
            reason=ResidencyReason.PENDING,
            demand=None,
            actionable=False,
            head=None,
            busy=False,
            observed_at=None,
            generation=0,
            attempts=0,
            mode=mode,
        )

    def to_payload(self) -> dict[str, Any]:
        return {
            'agent_name': self.agent_name,
            'mode': self.mode,
            'reason': _text(self.reason),
            'demand': self.demand,
            'actionable': self.actionable,
            'busy': self.busy,
            'head': self.head.to_payload() if self.head is not None else None,
            'pending_count': self.pending_count,
            'stale_heads': self.stale_heads,
            'summary_drift': self.summary_drift,
            'attempts': self.attempts,
            'generation': self.generation,
            'observed_at': self.observed_at,
            'next_attempt_in_s': self.next_attempt_in_s,
            'detail': self.detail,
        }


__all__ = [
    'ACTIVATING_MODE',
    'DEMAND_REASONS',
    'HEAD_CONTINUATION',
    'HEAD_EVENT',
    'HEAD_JOB',
    'HEAD_REPLY',
    'HEAD_REQUEST',
    'OBSERVE_ONLY_MODE',
    'ResidencyHead',
    'ResidencyObservation',
    'ResidencyReason',
]
