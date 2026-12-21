from __future__ import annotations

from ccbd.api_models import JobStatus, TargetKind
from mailbox_kernel import InboundEventStatus, InboundEventType
from message_bureau.facade_recording_common import job_id_from_payload_ref
from message_bureau.reply_payloads import delivery_job_id_from_payload, reply_id_from_payload

from ..admission import recover_admission
from ..dispatch_handoff import dispatch_handoff_evidence_for
from ..records import get_job
from ..context import build_job_runtime_context
from ..reply_delivery import claim_reply_delivery_start, claimable_reply_delivery_job_ids
from ..reply_delivery_runtime.common import is_reply_delivery_job, reply_delivery_inbound_event_id, reply_delivery_reply_id
from .models import QueuedTargetSlot
from .recovery import (
    RUNNABLE_AGENT_STATES,
    agent_accepts_dispatch,
    agent_is_draining,
    dispatch_suspended,
    refresh_slot_runtime_for_start,
)
from .start import dispatch_running_job, fail_provider_start, mark_running_job, should_start_execution

_PENDING_STATUSES = frozenset({JobStatus.ACCEPTED, JobStatus.QUEUED})
# Binding identity and authority generations a start decision is made against.
_RUNTIME_IDENTITY_FIELDS = (
    'agent_name',
    'provider',
    'backend_type',
    'desired_state',
    'pane_state',
    'health',
    'runtime_ref',
    'session_ref',
    'pane_id',
    'active_pane_id',
    'runtime_pid',
    'pid',
    'binding_generation',
    'runtime_generation',
    'daemon_generation',
)


def _resident(dispatcher, slot, job_id=None):
    if slot.target_kind is not TargetKind.AGENT:
        return True
    coordinator = getattr(dispatcher, '_residency', None)
    return coordinator is None or coordinator.can_claim(slot.target_name, job_id)


def start_next_queued_job(dispatcher, slot: QueuedTargetSlot):
    # The refreshed slot is the pre-claim gate: a missing, failed, binding-less,
    # disabled or draining runtime yields None before anything is claimed,
    # removed, marked running or injected into a pane.
    if not _resident(dispatcher, slot):
        return None
    slot = refresh_slot_runtime_for_start(dispatcher, slot)
    if slot is None:
        return None
    if dispatcher._message_bureau is not None and slot.target_kind is TargetKind.AGENT:
        return _start_agent_mailbox_job(dispatcher, slot)
    queued = dispatcher._state.queued_items_for(slot.target_kind, slot.target_name)
    job_id = next(iter(queued), None)
    if job_id is None:
        return None
    current = get_job(dispatcher, job_id)
    if current is None:
        return None
    return _start_candidate(dispatcher, current, slot)


def _start_agent_mailbox_job(dispatcher, slot: QueuedTargetSlot):
    queued_ids = set(dispatcher._state.queued_items_for(slot.target_kind, slot.target_name))
    head = _mailbox_head_event(dispatcher, slot.target_name)
    if head is None:
        return None
    if head.event_type is InboundEventType.TASK_REPLY:
        return _claim_reply_delivery(dispatcher, slot, queued_ids)
    if head.event_type is InboundEventType.TASK_REQUEST:
        # A crash between claim and publishing RUNNING leaves the original
        # head DELIVERING. Only a still-queued job with no send intent may resume.
        if head.status is InboundEventStatus.DELIVERING:
            candidate = job_id_from_payload_ref(head.payload_ref)
            if candidate not in queued_ids or dispatch_handoff_evidence_for(dispatcher, candidate) is not None:
                return None
            current = get_job(dispatcher, candidate)
            return _start_candidate(dispatcher, current, slot) if current is not None else None
        return _claim_request_job(dispatcher, slot, queued_ids)
    return None


def _mailbox_head_event(dispatcher, agent_name: str):
    control = getattr(dispatcher, '_message_bureau_control', None)
    kernel = getattr(control, '_mailbox_kernel', None)
    if kernel is None:
        return None
    return kernel.head_pending_event(agent_name)


def _claim_reply_delivery(dispatcher, slot: QueuedTargetSlot, queued_ids: set[str]):
    for candidate in claimable_reply_delivery_job_ids(dispatcher, slot.target_name):
        if candidate not in queued_ids:
            continue
        current = get_job(dispatcher, candidate)
        if current is None:
            dispatcher._state.remove_queued_for(slot.target_kind, slot.target_name, candidate)
            continue
        return _start_candidate(dispatcher, current, slot)
    return None


def _claim_request_job(dispatcher, slot: QueuedTargetSlot, queued_ids: set[str]):
    for candidate in dispatcher._message_bureau.claimable_request_job_ids(slot.target_name):
        if candidate not in queued_ids:
            continue
        current = get_job(dispatcher, candidate)
        if current is None:
            dispatcher._state.remove_queued_for(slot.target_kind, slot.target_name, candidate)
            continue
        return _start_candidate(dispatcher, current, slot)
    return None


def _start_candidate(dispatcher, job, slot):
    # Draft inspection and provider I/O can block; only claim and publish
    # RUNNING while serialized with admissions, cancellation and other ticks.
    evidence = _inspect_draft(dispatcher, job, slot)
    if evidence is None:
        return None
    with dispatcher._chain_transition_lock:
        recover_admission(dispatcher)
        if not _still_ready(dispatcher, job, slot, evidence):
            return None
        started_at = dispatcher._clock()
        execution = dispatcher._execution_service
        reserve = getattr(execution, 'reserve_start', None)
        token = reserve(job.job_id) if reserve else None
        running = None
        try:
            if not claim_reply_delivery_start(dispatcher, job, started_at=started_at):
                return None
            if evidence[0] is not None and evidence[0][1] is InboundEventType.TASK_REQUEST:
                kernel = dispatcher._message_bureau._mailbox_kernel
                if kernel.claim(job.agent_name, evidence[0][0], started_at=started_at) is None:
                    return None
            running = mark_running_job(dispatcher, job, slot=slot, started_at=started_at)
        except OSError as exc:
            # A write after publication can fail before a provider was called.
            # Leave a visible, recoverable terminal, never an orphan active job.
            published = get_job(dispatcher, job.job_id)
            if published is None or published.status is not JobStatus.RUNNING:
                raise
            return fail_provider_start(dispatcher, published, exc, failed_at=dispatcher._clock())
        finally:
            if running is None and token is not None:
                execution.release_start(job.job_id, token)
    return dispatch_running_job(dispatcher, running, slot=slot, started_at=started_at, token=token)


def _inspect_draft(dispatcher, job, slot):
    before = _start_evidence(dispatcher, job, slot)
    if slot.target_kind is TargetKind.AGENT and dispatcher._message_bureau is not None:
        head = before[0]
        if head is None:
            return None
        if is_reply_delivery_job(job):
            if (head[1] is not InboundEventType.TASK_REPLY or head[0] != reply_delivery_inbound_event_id(job)
                    or not reply_delivery_reply_id(job) or reply_id_from_payload(head[3]) != reply_delivery_reply_id(job)):
                return None
        elif head[1] is not InboundEventType.TASK_REQUEST or head[3] != f'job:{job.job_id}':
            return None
    if not _evidence_allows_start(before, job, slot):
        return None
    context = build_job_runtime_context(job, slot.runtime)
    if dispatcher._execution_service is not None and not should_start_execution(dispatcher, job, context):
        return None
    check = getattr(dispatcher._execution_service, 'draft_allows_start', None)
    # A private worker takes no interactive input: it has no composer draft to inspect.
    coordinator = getattr(dispatcher, '_residency', None)
    private = coordinator is not None and coordinator.private_worker(slot.target_name)
    if callable(check) and not private and not check(job, runtime_context=context):
        return None
    return before


def _still_ready(dispatcher, job, slot, before) -> bool:
    # Terminal inspection runs outside the dispatcher lock. Recheck cancellation,
    # mailbox head identity and payload, queue ownership, the runtime binding
    # identity/generation, and dispatch intent (disabled / drain / stopping)
    # after I/O, before taking the queue head.
    return (before is not None and _resident(dispatcher, slot, job.job_id)
            and _start_evidence(dispatcher, job, slot) == before and _dispatch_intent_clear(dispatcher, slot))


def _start_evidence(dispatcher, job, slot):
    head = _mailbox_head_event(dispatcher, slot.target_name) if slot.target_kind is TargetKind.AGENT else None
    current = get_job(dispatcher, job.job_id)
    runtime = _current_runtime(dispatcher, slot)
    return (
        None if head is None else (head.inbound_event_id, head.event_type, _head_job_id(head), head.payload_ref),
        None if current is None else (current.status, current.cancel_requested_at),
        job.job_id in dispatcher._state.queued_items_for(slot.target_kind, slot.target_name),
        dispatcher._state.active_job_for(slot.target_kind, slot.target_name),
        _runtime_identity(runtime),
        None if runtime is None else runtime.state,
    )


def _head_job_id(head) -> str | None:
    if head.event_type is InboundEventType.TASK_REQUEST:
        return job_id_from_payload_ref(head.payload_ref)
    if head.event_type is InboundEventType.TASK_REPLY:
        return delivery_job_id_from_payload(head.payload_ref)
    return None


def _evidence_allows_start(evidence, job, slot) -> bool:
    head, job_state, queued, active_job_id, runtime_identity, runtime_state = evidence
    if head is not None and head[2] != job.job_id:
        return False
    if job_state is None or job_state[0] != job.status or job_state[0] not in _PENDING_STATUSES:
        return False
    if job_state[1] is not None or not queued or active_job_id is not None:
        return False
    if slot.target_kind is not TargetKind.AGENT:
        return True
    # The runtime the start was decided on must still be the registry's current one.
    return runtime_state in RUNNABLE_AGENT_STATES and runtime_identity == _runtime_identity(slot.runtime)


def _dispatch_intent_clear(dispatcher, slot) -> bool:
    if dispatch_suspended(dispatcher):
        return False
    if slot.target_kind is not TargetKind.AGENT:
        return True
    return agent_accepts_dispatch(dispatcher, slot.target_name) and not agent_is_draining(
        dispatcher, slot.target_name
    )


def _current_runtime(dispatcher, slot):
    if slot.target_kind is not TargetKind.AGENT:
        return slot.runtime
    get = getattr(getattr(dispatcher, '_registry', None), 'get', None)
    return get(slot.target_name) if callable(get) else slot.runtime


def _runtime_identity(runtime):
    if runtime is None:
        return None
    return tuple(_identity_value(getattr(runtime, name, None)) for name in _RUNTIME_IDENTITY_FIELDS)


def _identity_value(value):
    text = str(value if value is not None else '').strip()
    return text or None


__all__ = ['start_next_queued_job']
