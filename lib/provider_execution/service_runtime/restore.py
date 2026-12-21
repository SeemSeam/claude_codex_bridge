from __future__ import annotations

from ccbd.api_models import JobRecord

from provider_execution.base import ProviderRuntimeContext
from provider_execution.dispatch_handoff import handoff_evidence_of

from .models import ExecutionRestoreResult
from .restore_helpers import (
    abandon_restore,
    adapter_or_result,
    ambiguous_handoff_result,
    persist_restored_submission,
    persisted_state_or_result,
    recover_pending_items,
    restarted_runtime_without_pending_result,
    restored_result,
    restore_preflight_result,
    resume_or_result,
    terminal_pending_result,
)


def restore_submission(
    service,
    job: JobRecord,
    *,
    runtime_context: ProviderRuntimeContext | None = None,
    defer_cleanup: bool = False,
    resume_unsent: bool = True,
) -> ExecutionRestoreResult:
    outcome = _restore(service, job, runtime_context, resume_unsent)
    # Dispatcher owns the receipt until its terminal outbox is durable.
    # Standalone recovery has no downstream commit and cleans up here.
    if not defer_cleanup and outcome.status in {'abandoned', 'handoff_unknown'}:
        service._state_store.remove(job.job_id)
    return outcome


def _restore(service, job, runtime_context, resume_unsent):
    preflight = restore_preflight_result(service, job)
    if preflight is not None:
        return preflight

    persisted, persisted_result = persisted_state_or_result(service, job)
    if persisted_result is not None:
        return persisted_result

    ambiguous = ambiguous_handoff_result(service, job, persisted)
    if ambiguous is not None:
        return ambiguous

    pending_items, _pending_decision = recover_pending_items(service, job.job_id, persisted)
    pending_result = terminal_pending_result(job, persisted, pending_items)
    if pending_result is not None:
        return pending_result
    if persisted.pending_decision is not None:
        # Replay the remaining items and known outcome without provider I/O.
        return restored_result(job, pending_items=pending_items)
    if not resume_unsent and handoff_evidence_of(persisted).replay_safe:
        return abandon_restore(service, job, reason='reply_delivery_does_not_resume', resume_capable=False)

    adapter, adapter_result = adapter_or_result(service, job)
    if adapter_result is not None:
        return adapter_result

    restored_context = runtime_context or persisted.runtime_context
    restarted_result = restarted_runtime_without_pending_result(
        service,
        adapter,
        job,
        persisted,
        pending_items,
        restored_context,
    )
    if restarted_result is not None:
        return restarted_result

    submission, resume_result = resume_or_result(
        adapter,
        service,
        job,
        persisted,
        pending_items,
        restored_context,
    )
    if resume_result is not None:
        return resume_result

    persist_restored_submission(
        service,
        job.job_id,
        submission,
        restored_context=restored_context,
        persisted=persisted,
        pending_items=pending_items,
    )
    return restored_result(job, pending_items=pending_items)


__all__ = ["restore_submission"]
