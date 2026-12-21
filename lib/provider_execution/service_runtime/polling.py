from __future__ import annotations

from contextlib import nullcontext

from completion.models import CompletionConfidence, CompletionDecision, CompletionStatus
from provider_execution.completion_authority import annotate_completion_authority
from provider_execution.dispatch_handoff import (
    INTENT, UNKNOWN, UNSENT, DispatchHandoffEvidence, handoff_state_for, handoff_unknown_reply,
)

from .models import ExecutionUpdate
from .persistence import persist_poll_intent, persist_submission, release_settled, retry_releases, settle_poll_intent
from .reliability import apply_reliability_progress, timeout_poll_result


def poll_updates(service) -> tuple[ExecutionUpdate, ...]:
    updates: list[ExecutionUpdate] = []
    now = service._clock()
    retry_releases(service)
    with _transition_lock(service):
        replayed_job_ids = drain_pending_replays(service, updates)
        active_items = list(service._active.items())

    for job_id, submission in active_items:
        if should_skip_active_job(job_id, replayed_job_ids):
            continue
        process_active_job(
            service,
            updates,
            job_id=job_id,
            submission=submission,
            now=now,
        )

    return tuple(updates)


def drain_pending_replays(service, updates: list[ExecutionUpdate]) -> set[str]:
    replayed_job_ids: set[str] = set()
    for job_id, replay in list(service._pending_replays.items()):
        items, decision = replay
        updates.append(ExecutionUpdate(job_id=job_id, items=items, decision=decision))
        replayed_job_ids.add(job_id)
        if should_keep_pending_replay(service, job_id=job_id, decision=decision):
            continue
        service._pending_replays.pop(job_id, None)
    return replayed_job_ids


def should_keep_pending_replay(service, *, job_id: str, decision) -> bool:
    return bool(
        decision is not None
        and decision.terminal
        and job_id not in service._active
    )


def should_skip_active_job(job_id: str, replayed_job_ids: set[str]) -> bool:
    return job_id in replayed_job_ids


def process_active_job(
    service,
    updates: list[ExecutionUpdate],
    *,
    job_id: str,
    submission,
    now: str,
) -> None:
    sending = handoff_state_for(submission.runtime_state) == UNSENT
    with _transition_lock(service):
        polling = getattr(service, '_polling', None)
        if polling is None:
            polling = service._polling = {}
        if service._active.get(job_id) is not submission or job_id in polling:
            return
        adapter = service._registry.get(submission.provider)
        if adapter is None:
            service._active.pop(job_id, None)
            return
        if sending:
            blocked = persist_poll_intent(service, job_id, now=now)
            if blocked is not None:
                _queue_unknown(service, submission, now, blocked)
                return
        polling[job_id] = sending

    try:
        _poll_once(service, updates, job_id, submission, adapter, now, sending)
    except Exception:
        # Preserve the original exception and durable intent. The next poll
        # delivers a terminal outcome, never a second call to the sender.
        with _transition_lock(service):
            if sending and service._active.get(job_id) is submission:
                _queue_unknown(service, submission, now, DispatchHandoffEvidence(INTENT, now, 'adapter_poll'))
        raise
    finally:
        with _transition_lock(service):
            polling.pop(job_id, None)


def _queue_unknown(service, submission, now, evidence):
    if not evidence.ambiguous:
        evidence = DispatchHandoffEvidence(UNKNOWN, now, 'conflicting_dispatch_markers')
    decision = CompletionDecision(
        terminal=True, status=CompletionStatus.INCOMPLETE, reason='dispatch_handoff_unknown',
        confidence=CompletionConfidence.DEGRADED, reply=handoff_unknown_reply(submission, actor='agent'),
        anchor_seen=False, reply_started=False, reply_stable=False, provider_turn_ref=None,
        source_cursor=None, finished_at=now, diagnostics=evidence.diagnostics(),
    )
    job_id = submission.job_id
    service._pending_replays[job_id] = ((), decision)
    service._active.pop(job_id, None)
    service._runtime_contexts.pop(job_id, None)


def _poll_once(service, updates, job_id, submission, adapter, now, sending):
    result = adapter.poll(submission, now=now)
    if result is None:
        result = timeout_poll_result(
            service,
            job_id=job_id,
            submission=submission,
            adapter=adapter,
            now=now,
        )
        if result is None:
            if sending:
                with _transition_lock(service):
                    if service._active.get(job_id) is submission:
                        settle_poll_intent(service, job_id, now=now, submission=submission)
            return
    else:
        result = apply_reliability_progress(
            result,
            previous_submission=submission,
            now=now,
        )
        if result.decision is None:
            timeout_result = timeout_poll_result(
                service,
                job_id=job_id,
                submission=result.submission,
                adapter=adapter,
                now=now,
            )
            if timeout_result is not None:
                result = timeout_result

    result = _annotate_poll_result_authority(result)
    settled = None
    with _transition_lock(service):
        if service._active.get(job_id) is not submission:
            return
        service._active[job_id] = result.submission
        try:
            persist_submission(
                service,
                job_id,
                pending_decision=terminal_pending_decision(result.decision),
                pending_items=result.items,
            )
        except Exception:
            service._active[job_id] = submission
            raise
        if not should_emit_update(result):
            return

        updates.append(
            ExecutionUpdate(
                job_id=job_id,
                items=result.items,
                decision=result.decision,
                submission=result.submission,
            )
        )
        if terminal_pending_decision(result.decision) is not None:
            service._active.pop(job_id, None)
            service._runtime_contexts.pop(job_id, None)
            settled = result.submission
    if settled is not None:
        release_settled(service, settled)  # the terminal result is durable


def terminal_pending_decision(decision):
    if decision is None or not decision.terminal:
        return None
    return decision


def should_emit_update(result) -> bool:
    return bool(result.items or result.decision is not None)


def _annotate_poll_result_authority(result):
    decision = annotate_completion_authority(
        result.submission,
        result.decision,
        authority='provider_execution',
    )
    if decision is result.decision:
        return result
    return type(result)(
        submission=result.submission,
        items=result.items,
        decision=decision,
    )


def _transition_lock(service):
    return getattr(service, '_active_transition_lock', nullcontext())


__all__ = ["poll_updates"]
