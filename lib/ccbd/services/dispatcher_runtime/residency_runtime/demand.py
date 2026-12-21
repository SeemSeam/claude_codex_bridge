from __future__ import annotations

from dataclasses import dataclass, replace

from ccbd.api_models import JobStatus, TargetKind
from mailbox_kernel import InboundEventStatus, InboundEventType
from message_bureau.callback_edges import CallbackEdgeState
from message_bureau.facade_recording_common import job_id_from_payload_ref
from message_bureau.models import AttemptState
from message_bureau.reply_payloads import delivery_job_id_from_payload, reply_id_from_payload

from .models import (
    HEAD_CONTINUATION,
    HEAD_EVENT,
    HEAD_JOB,
    HEAD_REPLY,
    HEAD_REQUEST,
    ResidencyHead,
    ResidencyReason,
)

_TERMINAL_EVENT_STATUSES = frozenset(
    {
        InboundEventStatus.CONSUMED,
        InboundEventStatus.SUPERSEDED,
        InboundEventStatus.ABANDONED,
    }
)
_TERMINAL_ATTEMPT_STATES = frozenset(
    {
        AttemptState.COMPLETED,
        AttemptState.INCOMPLETE,
        AttemptState.FAILED,
        AttemptState.CANCELLED,
        AttemptState.SUPERSEDED,
        AttemptState.DEAD_LETTER,
    }
)
_UNLINKED_EDGE_STATES = frozenset(
    {
        CallbackEdgeState.PENDING,
        CallbackEdgeState.CHILD_COMPLETED,
        CallbackEdgeState.CONTINUATION_SUBMITTED,
    }
)
_PENDING_JOB_STATUSES = frozenset({JobStatus.ACCEPTED, JobStatus.QUEUED})
_CHAIN_EDGE_OPTION = 'chain_edge_id'
# Liveness costs a few reverse log reads per event; beyond this the event counts as live.
_LIVENESS_LIMIT = 128


@dataclass(frozen=True)
class BureauStores:
    """Read-only handles to the ledgers behind the mailboxes."""

    inbound: object | None = None
    message: object | None = None
    attempt: object | None = None
    reply: object | None = None
    mailbox: object | None = None
    callback_edges: object | None = None


@dataclass(frozen=True)
class DemandScan:
    head: ResidencyHead | None
    active_job_id: str | None
    pending_count: int
    stale_heads: int
    summary_drift: bool


def resolve_stores(dispatcher) -> BureauStores:
    control = getattr(dispatcher, '_message_bureau_control', None)
    bureau = getattr(dispatcher, '_message_bureau', None)
    return BureauStores(
        inbound=getattr(control, '_inbound_store', None),
        message=getattr(control, '_message_store', None),
        attempt=getattr(control, '_attempt_store', None),
        reply=getattr(control, '_reply_store', None),
        mailbox=getattr(control, '_mailbox_store', None),
        callback_edges=getattr(bureau, '_callback_edge_store', None),
    )


def scan_demand(dispatcher, agent_name: str, stores: BureauStores | None = None) -> DemandScan:
    """Read the agent's real pending work without changing any ledger.

    The mailbox summary is a derived view and can lag its inbound history, so the
    head comes from the history itself. A reply that has no delivery job yet and
    a chain continuation that has no job yet are demand at queue depth zero.
    """
    stores = stores or resolve_stores(dispatcher)
    state = dispatcher._state
    active_job_id = state.active_job(agent_name)
    events = _open_events(stores, agent_name)
    live: list = []
    stale = 0
    for index, event in enumerate(events):
        if index >= _LIVENESS_LIMIT or _event_is_live(stores, event):
            live.append(event)
        else:
            stale += 1
    head = None
    for position, event in enumerate(live, start=1):
        candidate = _pending_head_for_event(dispatcher, event)
        if candidate is None:
            continue
        head = replace(candidate, position=position)
        break
    if head is None:
        head = _head_without_event(dispatcher, agent_name, stores)
    summary_depth = _summary_depth(stores, agent_name)
    return DemandScan(
        head=head,
        active_job_id=active_job_id,
        pending_count=len(events),
        stale_heads=stale,
        summary_drift=summary_depth is not None and summary_depth != len(events),
    )


def _open_events(stores: BureauStores, agent_name: str) -> list:
    if stores.inbound is None:
        return []
    # Replacing a value preserves the original FIFO position of its key.
    latest = {record.inbound_event_id: record for record in stores.inbound.list_agent(agent_name)}
    return [record for record in latest.values() if record.status not in _TERMINAL_EVENT_STATUSES]


def _event_is_live(stores: BureauStores, event) -> bool:
    """Mirror of the bureau's head liveness rule, without abandoning what it rejects."""
    if stores.message is None:
        return True
    if stores.message.get_latest(event.message_id) is None:
        return False
    attempt = stores.attempt.get_latest(event.attempt_id) if event.attempt_id and stores.attempt is not None else None
    if event.attempt_id and stores.attempt is not None and attempt is None:
        return False
    if event.event_type is InboundEventType.TASK_REQUEST and attempt is not None:
        return attempt.attempt_state not in _TERMINAL_ATTEMPT_STATES
    if event.event_type is InboundEventType.TASK_REPLY and stores.reply is not None:
        reply_id = reply_id_from_payload(event.payload_ref)
        return bool(reply_id) and stores.reply.get_latest(reply_id) is not None
    return True


def _pending_head_for_event(dispatcher, event) -> ResidencyHead | None:
    """Head for a live event that still owes the agent work; None when it owes none."""
    shared = {
        'inbound_event_id': event.inbound_event_id,
        'event_type': event.event_type.value,
        'status': event.status.value,
        'message_id': event.message_id,
        'attempt_id': event.attempt_id,
    }
    if event.event_type is InboundEventType.TASK_REQUEST:
        job_id = job_id_from_payload_ref(event.payload_ref)
        if not job_id:
            return ResidencyHead(kind=HEAD_REQUEST, reason=ResidencyReason.EVENT_PENDING, materialized=False, **shared)
        job = dispatcher.get(job_id)
        if job is None:
            return None
        if _cancel_blocks(job):
            return ResidencyHead(kind=HEAD_REQUEST, reason=ResidencyReason.JOB_CANCELLED, job_id=job_id, materialized=True, **shared)
        if job.status not in _PENDING_JOB_STATUSES:
            return None
        edge_id = str(dict(getattr(job.request, 'route_options', None) or {}).get(_CHAIN_EDGE_OPTION) or '').strip()
        reason = ResidencyReason.CONTINUATION_QUEUED if edge_id else ResidencyReason.REQUEST_QUEUED
        return ResidencyHead(kind=HEAD_REQUEST, reason=reason, job_id=job_id, materialized=True, **shared)
    if event.event_type is InboundEventType.TASK_REPLY:
        reply_id = reply_id_from_payload(event.payload_ref)
        delivery_job_id = delivery_job_id_from_payload(event.payload_ref)
        job = dispatcher.get(delivery_job_id) if delivery_job_id else None
        if job is None:
            # The delivery job is created on demand; a missing one is re-created by repair.
            return ResidencyHead(
                kind=HEAD_REPLY,
                reason=ResidencyReason.REPLY_UNMATERIALIZED,
                job_id=delivery_job_id,
                reply_id=reply_id,
                materialized=False,
                **shared,
            )
        if _cancel_blocks(job):
            return ResidencyHead(kind=HEAD_REPLY, reason=ResidencyReason.JOB_CANCELLED, job_id=delivery_job_id, reply_id=reply_id, materialized=True, **shared)
        if job.status not in _PENDING_JOB_STATUSES:
            return None
        return ResidencyHead(kind=HEAD_REPLY, reason=ResidencyReason.REPLY_DELIVERY_PENDING, job_id=delivery_job_id, reply_id=reply_id, materialized=True, **shared)
    return ResidencyHead(kind=HEAD_EVENT, reason=ResidencyReason.EVENT_PENDING, materialized=None, **shared)


def _cancel_blocks(job) -> bool:
    return job.status is JobStatus.CANCELLED or bool(job.cancel_requested_at)


def _head_without_event(dispatcher, agent_name: str, stores: BureauStores) -> ResidencyHead | None:
    """Demand the inbound history does not show yet: queued jobs and owed chain continuations."""
    queued = dispatcher._state.queued_items_for(TargetKind.AGENT, agent_name)
    if queued:
        return ResidencyHead(kind=HEAD_JOB, reason=ResidencyReason.JOB_WITHOUT_EVENT, job_id=queued[0])
    if stores.callback_edges is None:
        return None
    latest = stores.callback_edges.list_latest()
    continuations: dict[str, object] | None = None
    for edge in latest:
        if edge.callback_target_agent != agent_name or edge.continuation_job_id:
            continue
        if edge.state not in _UNLINKED_EDGE_STATES:
            continue
        if edge.state is CallbackEdgeState.PENDING and _job_outstanding(dispatcher, edge.child_job_id):
            continue
        if continuations is None:
            continuations = _continuation_jobs(dispatcher, agent_name)
        job = continuations.get(edge.edge_id)
        if job is None:
            return ResidencyHead(
                kind=HEAD_CONTINUATION,
                reason=ResidencyReason.CONTINUATION_DUE,
                edge_id=edge.edge_id,
                message_id=edge.parent_message_id,
            )
        if job.status in _PENDING_JOB_STATUSES and job.job_id not in queued:
            return ResidencyHead(
                kind=HEAD_CONTINUATION,
                reason=ResidencyReason.CONTINUATION_QUEUED,
                edge_id=edge.edge_id,
                job_id=job.job_id,
                message_id=edge.parent_message_id,
            )
    return None


def _continuation_jobs(dispatcher, agent_name: str) -> dict[str, object]:
    """Continuation jobs already in the job log, by chain edge, as callback repair links them."""
    job_store = getattr(dispatcher, '_job_store', None)
    if job_store is None:
        return {}
    existing: dict[str, object] = {}
    for job in job_store.list_agent(agent_name):
        edge_id = str(dict(getattr(job.request, 'route_options', None) or {}).get(_CHAIN_EDGE_OPTION) or '').strip()
        if edge_id:
            existing[edge_id] = job
    return existing


def _job_outstanding(dispatcher, job_id: str) -> bool:
    target = dispatcher._state.target_for_job(job_id)
    if target is None:
        return False
    if dispatcher._state.active_job_for(target[0], target[1]) == job_id:
        return True
    return job_id in dispatcher._state.queued_items_for(target[0], target[1])


def _summary_depth(stores: BureauStores, agent_name: str) -> int | None:
    if stores.mailbox is None:
        return None
    try:
        record = stores.mailbox.load(agent_name)
    except Exception:
        return None
    return None if record is None else int(record.queue_depth)


__all__ = ['BureauStores', 'DemandScan', 'resolve_stores', 'scan_demand']
