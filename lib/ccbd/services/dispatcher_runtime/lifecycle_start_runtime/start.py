from __future__ import annotations

from dataclasses import replace

from agents.models import AgentState
from completion.models import CompletionConfidence, CompletionDecision, CompletionStatus
from provider_core.registry import TEST_DOUBLE_PROVIDER_NAMES
from provider_execution.dispatch_handoff import handoff_unknown_reply
from provider_execution.service import StartRevoked

from ccbd.api_models import JobRecord, JobStatus, TargetKind

from ..context import build_job_runtime_context
from ..dispatch_handoff import dispatch_handoff_evidence_for
from ..records import append_event, append_job
from ..reply_delivery import is_reply_delivery_job
from ..reply_delivery_runtime.start_completion import (
    complete_reply_delivery_after_start,
)
from ..runtime_state import sync_runtime
from .models import QueuedTargetSlot

def write_running_snapshot(dispatcher, running: JobRecord, *, started_at: str) -> None:
    if dispatcher._completion_tracker is not None:
        tracked = dispatcher._completion_tracker.start(running, started_at=started_at)
        dispatcher._snapshot_writer.write_completion(
            job_id=running.job_id,
            agent_name=running.agent_name,
            profile_family=dispatcher._profile_family_for_job(running),
            state=tracked.state,
            decision=tracked.decision,
            updated_at=started_at,
        )
        return
    dispatcher._snapshot_writer.write_pending(
        job_id=running.job_id,
        agent_name=running.agent_name,
        profile_family=dispatcher._profile_family_for_job(running),
    )


def mark_running_job(
    dispatcher,
    current: JobRecord,
    *,
    slot: QueuedTargetSlot,
    started_at: str,
) -> JobRecord:
    running = replace(current, status=JobStatus.RUNNING, updated_at=started_at)
    if dispatcher._message_bureau is not None:
        dispatcher._message_bureau.mark_attempt_started(running, started_at=started_at)
    append_job(dispatcher, running)
    dispatcher._state.remove_queued_for(slot.target_kind, slot.target_name, running.job_id)
    dispatcher._state.mark_active_for(running.target_kind, running.target_name, running.job_id)
    append_event(dispatcher, running, 'job_started', {'status': JobStatus.RUNNING.value}, timestamp=started_at)
    write_running_snapshot(dispatcher, running, started_at=started_at)
    if slot.requires_runtime_sync:
        sync_runtime(dispatcher, running.agent_name, state=AgentState.BUSY)
    return running


def dispatch_running_job(dispatcher, running: JobRecord, *, slot: QueuedTargetSlot, started_at: str, token) -> JobRecord | None:
    runtime_context = build_job_runtime_context(running, slot.runtime)
    submission = None
    if dispatcher._execution_service is not None:
        try:
            submission = dispatcher._execution_service.start(
                running,
                runtime_context=runtime_context,
                **({'reservation': token} if token is not None else {}),
            )
        except StartRevoked:
            return None
        except Exception as exc:
            return fail_provider_start(dispatcher, running, exc, failed_at=dispatcher._clock())
    if is_reply_delivery_job(running) and dispatcher._execution_service is not None:
        return complete_reply_delivery_after_start(
            dispatcher,
            running,
            started_at=started_at,
            submission=submission,
        )
    return running


def fail_provider_start(dispatcher, running: JobRecord, exc: Exception, *, failed_at: str) -> JobRecord:
    diagnostics = {
        'error_type': type(exc).__name__,
        'provider': running.provider,
        'provider_start_error': str(exc),
    }
    reply = ''
    evidence = dispatch_handoff_evidence_for(dispatcher, running.job_id)
    if evidence is not None and evidence.ambiguous:
        # The adapter call raised while its dispatch outcome was unrecorded:
        # the prompt may have reached the provider, so nothing may replay it.
        diagnostics.update(evidence.diagnostics())
        reply = handoff_unknown_reply(running, actor='agent')
    append_event(
        dispatcher,
        running,
        'provider_start_failed',
        diagnostics,
        timestamp=failed_at,
    )
    decision = CompletionDecision(
        terminal=True,
        status=CompletionStatus.FAILED,
        reason='provider_start_failed',
        confidence=CompletionConfidence.EXACT,
        reply=reply,
        anchor_seen=False,
        reply_started=False,
        reply_stable=False,
        provider_turn_ref=None,
        source_cursor=None,
        finished_at=failed_at,
        diagnostics=diagnostics,
    )
    return dispatcher.complete(running.job_id, decision)


def should_start_execution(dispatcher, current: JobRecord, runtime_context) -> bool:
    if runtime_context is None:
        return False
    if not bool(getattr(dispatcher, '_require_actionable_runtime_binding_for_execution', False)):
        return True
    if str(current.provider or '').strip().lower() in TEST_DOUBLE_PROVIDER_NAMES:
        return True
    if current.target_kind is not TargetKind.AGENT:
        return True

    runtime_ref = str(runtime_context.runtime_ref or '').strip()
    backend_type = str(runtime_context.backend_type or '').strip().lower()
    if backend_type in {'headless', 'pty-backed'}:
        return True
    scheme, _, target = runtime_ref.partition(':')
    return bool(scheme.strip() and target.strip())


__all__ = ['dispatch_running_job', 'fail_provider_start', 'mark_running_job', 'should_start_execution', 'write_running_snapshot']
