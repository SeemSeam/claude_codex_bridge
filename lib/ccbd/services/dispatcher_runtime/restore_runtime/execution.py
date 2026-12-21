from __future__ import annotations

from dataclasses import replace

from agents.models import AgentState
from ccbd.api_models import TargetKind
from ccbd.models import CcbdRestoreEntry
from completion.models import CompletionConfidence, CompletionDecision, CompletionStatus

from ..context import build_job_runtime_context
from ..dispatch_handoff import dispatch_handoff_evidence_for
from ..records import append_event, get_job
from ..reply_delivery import is_reply_delivery_job
from ..reply_delivery_runtime.decisions import reply_delivery_failed_decision
from ..runtime_state import sync_runtime
from provider_execution.dispatch_handoff import UNKNOWN, handoff_unknown_reply, is_ambiguous_handoff_decision


def _restore_entry(current, restored) -> CcbdRestoreEntry:
    return CcbdRestoreEntry(
        job_id=current.job_id,
        agent_name=current.agent_name,
        provider=current.provider,
        status=restored.status,
        reason=restored.reason,
        resume_capable=restored.resume_capable,
        pending_items_count=restored.pending_items_count,
    )


def _ensure_completion_tracker(dispatcher, current) -> None:
    if dispatcher._completion_tracker is not None and dispatcher._completion_tracker.current(current.job_id) is None:
        dispatcher._completion_tracker.start(current, started_at=current.updated_at)


def _complete_terminal_pending(dispatcher, current, restored):
    _ensure_completion_tracker(dispatcher, current)
    return dispatcher.complete(current.job_id, restored.decision)


def _mark_restored(dispatcher, current, *, target_kind: TargetKind):
    _ensure_completion_tracker(dispatcher, current)
    if target_kind is TargetKind.AGENT:
        sync_runtime(dispatcher, current.agent_name, state=AgentState.BUSY)
    return current


def _failed_restore_decision(dispatcher, current, restored):
    failed_at = dispatcher._clock()
    status, reason, extra_diagnostics = _restore_failure_decision_shape(restored)
    diagnostics = {
        'restore_status': restored.status,
        'restore_reason': restored.reason,
        'resume_capable': restored.resume_capable,
        **extra_diagnostics,
    }
    append_event(
        dispatcher,
        current,
        'execution_restore_failed',
        diagnostics,
        timestamp=failed_at,
    )
    decision = CompletionDecision(
        terminal=True,
        status=status,
        reason=reason,
        confidence=CompletionConfidence.DEGRADED,
        reply='',
        anchor_seen=False,
        reply_started=False,
        reply_stable=False,
        provider_turn_ref=None,
        source_cursor=None,
        finished_at=failed_at,
        diagnostics=diagnostics,
    )
    if is_ambiguous_handoff_decision(decision):
        decision = replace(decision, reply=handoff_unknown_reply(current, actor='agent'))
    return dispatcher.complete(current.job_id, decision)


def _restore_failure_decision_shape(restored) -> tuple[CompletionStatus, str, dict[str, object]]:
    reason = str(restored.reason or '').strip()
    if reason == 'provider_runtime_restarted_without_pending_replay':
        return (
            CompletionStatus.FAILED,
            'runtime_unavailable',
            {
                'delivery_retryable': True,
                'error_type': 'runtime_unavailable',
                'no_reply_reason': 'provider_runtime_restarted_without_pending_replay',
            },
        )
    if reason == 'dispatch_handoff_unknown':
        # The prompt may already be in the provider: no restart, repair, or
        # retry may replay it, so it stays visibly unresolved for the caller.
        return (
            CompletionStatus.INCOMPLETE,
            'ccbd_restart_dispatch_handoff_unknown',
            {
                'dispatch_handoff': UNKNOWN,
                'dispatch_handoff_reason': 'no_outcome_recorded',
                'automatic_retry': False,
                'delivery_retryable': False,
                'no_reply_reason': 'dispatch_handoff_unknown',
            },
        )
    return CompletionStatus.INCOMPLETE, 'ccbd_restart_requires_resubmit', {}


def _restore_reply_delivery_job(dispatcher, current, *, target_kind: TargetKind):
    """Restart of a reply delivery, decided by handoff evidence.

    Only a proven-unsent delivery goes back to the queue (the bounded
    pre-send requeue). A delivery whose prompt already left CCB is observed
    to its turn end instead of being sent twice; one with no recorded outcome
    is ended visibly and never replayed.
    """
    evidence = dispatch_handoff_evidence_for(dispatcher, current.job_id)
    if evidence is not None:
        runtime = dispatcher._registry.get(current.agent_name) if target_kind is TargetKind.AGENT else None
        restored = dispatcher._execution_service.restore(
            current, runtime_context=build_job_runtime_context(current, runtime),
            defer_cleanup=True, resume_unsent=False,
        )
        entry = _restore_entry(current, restored)
        if restored.status == 'terminal_pending' and restored.decision is not None:
            return _complete_terminal_pending(dispatcher, current, restored), entry
        if restored.restored:
            return _mark_restored(dispatcher, current, target_kind=target_kind), entry
    if evidence is not None and evidence.ambiguous:
        return _end_unreplayed_reply_delivery(
            dispatcher,
            current,
            evidence,
            reason='reply_delivery_handoff_unknown',
            entry_status='handoff_unknown',
            entry_reason='dispatch_handoff_unknown',
        )
    if evidence is not None and evidence.dispatched:
        # The prompt left CCB but its turn can no longer be observed; sending
        # it again would duplicate the reply, so the delivery ends unreplayed.
        return _end_unreplayed_reply_delivery(
            dispatcher,
            current,
            evidence,
            reason='reply_delivery_receipt_unknown',
            entry=entry,
        )
    return _end_unreplayed_reply_delivery(
        dispatcher,
        current,
        evidence,
        reason='reply_delivery_restart_requeued',
        entry_status='abandoned',
        entry_reason='reply_delivery_does_not_resume',
    )


def _end_unreplayed_reply_delivery(
    dispatcher,
    current,
    evidence,
    *,
    reason: str,
    entry_status: str | None = None,
    entry_reason: str | None = None,
    entry: CcbdRestoreEntry | None = None,
):
    diagnostics = {
        'restore_status': entry_status if entry is None else entry.status,
        'restore_reason': entry_reason if entry is None else entry.reason,
    }
    if evidence is not None:
        diagnostics.update(evidence.diagnostics())
    repaired = dispatcher.complete(
        current.job_id,
        reply_delivery_failed_decision(
            current,
            finished_at=dispatcher._clock(),
            reason=reason,
            diagnostics=diagnostics,
        ),
    )
    if entry is None:
        entry = CcbdRestoreEntry(
            job_id=current.job_id,
            agent_name=current.agent_name,
            provider=current.provider,
            status=entry_status,
            reason=entry_reason,
            resume_capable=False,
            pending_items_count=0,
        )
    return repaired, entry


def _restore_current_job(dispatcher, *, target_kind: TargetKind, job_id: str):
    current = get_job(dispatcher, job_id)
    if current is None or current.status is not dispatcher._running_status:
        return None, None
    if is_reply_delivery_job(current):
        return _restore_reply_delivery_job(dispatcher, current, target_kind=target_kind)
    runtime = dispatcher._registry.get(current.agent_name) if target_kind is TargetKind.AGENT else None
    runtime_context = build_job_runtime_context(current, runtime)
    restored = dispatcher._execution_service.restore(current, runtime_context=runtime_context, defer_cleanup=True)
    entry = _restore_entry(current, restored)
    if restored.status == 'terminal_pending' and restored.decision is not None:
        return _complete_terminal_pending(dispatcher, current, restored), entry
    if restored.restored:
        return _mark_restored(dispatcher, current, target_kind=target_kind), entry
    return _failed_restore_decision(dispatcher, current, restored), entry


def restore_running_jobs(dispatcher) -> tuple:
    if dispatcher._execution_service is None:
        return ()
    restored_or_completed: list = []
    restore_entries: list[CcbdRestoreEntry] = []
    dispatcher._last_restore_generated_at = dispatcher._clock()
    for target_kind, _target_name, job_id in dispatcher._state.active_items():
        authority_check = getattr(dispatcher, '_startup_authority_check', None)
        if callable(authority_check):
            authority_check()
        result, entry = _restore_current_job(dispatcher, target_kind=target_kind, job_id=job_id)
        if entry is None:
            continue
        restore_entries.append(entry)
        restored_or_completed.append(result)
    dispatcher._last_restore_entries = tuple(restore_entries)
    return tuple(restored_or_completed)


__all__ = ["restore_running_jobs"]
