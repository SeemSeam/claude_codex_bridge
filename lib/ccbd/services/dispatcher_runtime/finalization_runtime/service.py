from __future__ import annotations

from dataclasses import replace

from completion.models import CompletionDecision, CompletionStatus
from provider_execution.dispatch_handoff import UNKNOWN, DispatchHandoffEvidence, is_ambiguous_handoff_decision

from ..dispatch_handoff import dispatch_handoff_evidence_for

from ..records import get_job
from ..reply_delivery import prepare_reply_deliveries, resolve_reply_delivery_terminal
from ..frontdesk_handoff import enforce_frontdesk_boundary
from .message_bureau import record_message_bureau_completion
from .outbox import pending_terminal
from .persistence import finish_terminal_runtime, persist_terminal_completion


def complete_job(dispatcher, job_id: str, decision: CompletionDecision):
    if not decision.terminal:
        raise dispatcher._dispatch_error('complete requires a terminal completion decision')
    terminal = None
    try:
        with dispatcher._chain_transition_lock, pending_terminal(dispatcher):
            current = get_job(dispatcher, job_id)
            if current is None:
                raise dispatcher._dispatch_error(f'unknown job: {job_id}')
            if current.status in dispatcher._terminal_event_by_status:
                return current

            finished_at = decision.finished_at or dispatcher._clock()
            decision = enforce_frontdesk_boundary(dispatcher, current, decision, finished_at=finished_at)
            decision = _with_handoff(dispatcher, current, decision, finished_at)
            terminal, decision, prior_snapshot = persist_terminal_completion(
                dispatcher, current, decision, finished_at=finished_at,
            )
            terminal, _reply_decision, retry_scheduled = record_message_bureau_completion(
                dispatcher, current, terminal, decision, finished_at=finished_at, prior_snapshot=prior_snapshot,
            )
            resolve_reply_delivery_terminal(dispatcher, terminal, finished_at=finished_at)
    finally:
        if terminal is not None:
            finish_terminal_runtime(dispatcher, current)
    if retry_scheduled:
        return terminal
    if bool(getattr(dispatcher, '_auto_reply_delivery_on_complete', False)):
        prepare_reply_deliveries(dispatcher)
    return terminal


def _with_handoff(dispatcher, current, decision, finished_at):
    if decision.status not in {CompletionStatus.FAILED, CompletionStatus.INCOMPLETE}:
        return decision
    evidence = dispatch_handoff_evidence_for(dispatcher, current.job_id)
    if evidence is None or not evidence.ambiguous:
        if is_ambiguous_handoff_decision(decision) or decision.reason == 'draft_guard_send_unknown':
            evidence = DispatchHandoffEvidence(UNKNOWN, finished_at, decision.reason)
        elif evidence is None or evidence.replay_safe:
            return decision
    diagnostics = {**decision.diagnostics, **evidence.diagnostics()}
    if evidence.dispatched and ('restore_status' in diagnostics or current.request.message_type == 'reply_delivery'):
        diagnostics.update(automatic_retry=False, delivery_retryable=False)
    return replace(decision, diagnostics=diagnostics)


__all__ = ['complete_job']
