from __future__ import annotations

from dataclasses import replace

from completion.models import CompletionDecision, CompletionSourceKind

from provider_execution.base import ProviderSubmission
from provider_execution.capabilities import execution_restore_capability
from provider_execution.dispatch_handoff import (
    INTENT,
    DispatchHandoffEvidence,
    evidence_for,
    handoff_evidence_of,
    UNKNOWN,
)
from provider_execution.state_models import PersistedExecutionState


def acknowledge(service, job_id: str) -> None:
    service._pending_replays.pop(job_id, None)
    if service._state_store is None:
        return
    persisted = service._state_store.load(job_id)
    if persisted is None:
        return
    service._state_store.save(
        replace(
            persisted,
            persisted_at=service._clock(),
            pending_items=(),
            applied_event_seqs=(),
        )
    )


def acknowledge_item(service, job_id: str, *, event_seq: int | None) -> None:
    if event_seq is None or service._state_store is None:
        return
    persisted = service._state_store.load(job_id)
    if persisted is None or not persisted.pending_items:
        return
    service._state_store.save(
        replace(
            persisted,
            persisted_at=service._clock(),
            applied_event_seqs=tuple(sorted({*persisted.applied_event_seqs, int(event_seq)})),
        )
    )


def persist_submission(
    service,
    job_id: str,
    *,
    pending_decision: CompletionDecision | None = None,
    pending_items: tuple = (),
    applied_event_seqs: tuple[int, ...] = (),
) -> None:
    if service._state_store is None:
        return
    submission = service._active.get(job_id)
    if submission is None:
        return
    adapter = service._registry.get(submission.provider)
    capability = execution_restore_capability(adapter, provider=submission.provider)
    runtime_state: dict[str, object] = {}
    resume_capable = False
    if adapter is not None:
        exporter = getattr(adapter, "export_runtime_state", None)
        if callable(exporter):
            exported = exporter(submission)
            if exported is not None:
                runtime_state = dict(exported)
                resume_capable = callable(getattr(adapter, "resume", None))
    runtime_state = with_reliability_state(runtime_state, submission.runtime_state)
    if submission.runtime_state.get('draft_guard_enabled'):
        runtime_state.update({key: value for key, value in submission.runtime_state.items()
                              if key.startswith('draft_guard_') or key == 'prompt_sent'})
        if submission.provider == 'codex' and submission.runtime_state.get('prompt_sent') is False:
            runtime_state['pending_prompt'] = submission.runtime_state.get('pending_prompt', '')
    now = service._clock()
    persisted = PersistedExecutionState(
        submission=ProviderSubmission(
            job_id=submission.job_id,
            agent_name=submission.agent_name,
            provider=submission.provider,
            accepted_at=submission.accepted_at,
            ready_at=submission.ready_at,
            source_kind=submission.source_kind,
            reply=submission.reply,
            status=submission.status,
            reason=submission.reason,
            confidence=submission.confidence,
            diagnostics={**dict(submission.diagnostics or {}), **capability},
            runtime_state=runtime_state,
        ),
        runtime_context=service._runtime_contexts.get(job_id),
        resume_capable=resume_capable,
        persisted_at=now,
        pending_decision=pending_decision,
        pending_items=tuple(pending_items),
        applied_event_seqs=tuple(sorted({int(value) for value in applied_event_seqs})),
        dispatch_handoff=evidence_for(submission, now=now),
    )
    service._state_store.save(persisted)


def persist_start_intent(service, job, *, runtime_context, now: str) -> None:
    """Write-ahead record: the adapter call about to run may dispatch a prompt.

    Must complete before ``adapter.start`` so a stop inside that call leaves
    ``intent`` on disk, which restore treats as an ambiguous handoff.
    """
    state_store = getattr(service, '_state_store', None)
    if state_store is None:
        return
    previous = state_store.load(job.job_id)
    if previous is None:
        previous = PersistedExecutionState(
            submission=ProviderSubmission(
                job_id=job.job_id,
                agent_name=job.agent_name,
                provider=str(job.provider or ''),
                accepted_at=now,
                ready_at=now,
                source_kind=CompletionSourceKind.SESSION_EVENT_LOG,
                reply='',
                reason=INTENT,
                diagnostics={'mode': INTENT},
            ),
            runtime_context=runtime_context,
            resume_capable=False,
            persisted_at=now,
        )
    state_store.save(_armed(previous, now=now, reason='adapter_start'))


def persist_poll_intent(service, job_id: str, *, now: str) -> DispatchHandoffEvidence | None:
    """Arm intent before a poll that may dispatch a still-unsent prompt.

    Adapters with a deferred send dispatch from ``poll``; without this a stop
    between the send and the post-poll persist would leave ``unsent`` on disk
    and the restart would send the prompt a second time.
    """
    state_store = getattr(service, '_state_store', None)
    if state_store is None:
        return
    previous = state_store.load(job_id)
    if previous is None:
        return DispatchHandoffEvidence(UNKNOWN, now, 'poll_state_missing')
    evidence = handoff_evidence_of(previous)
    if not evidence.replay_safe:
        return evidence
    state_store.save(_armed(previous, now=now, reason='adapter_poll'))
    return None


def _armed(previous: PersistedExecutionState, *, now: str, reason: str) -> PersistedExecutionState:
    return replace(
        previous,
        persisted_at=now,
        dispatch_handoff=DispatchHandoffEvidence(state=INTENT, updated_at=now, reason=reason),
    )


def settle_poll_intent(service, job_id: str, *, now: str, submission) -> None:
    """Replace an armed poll intent with the evidence of an unchanged submission.

    A poll that produced nothing dispatched nothing; leaving ``intent`` armed
    would turn a later stop during a plain readiness wait into a false
    ambiguous handoff. Every other poll outcome re-persists through
    ``persist_submission`` and settles the intent the same way.
    """
    state_store = getattr(service, '_state_store', None)
    if state_store is None:
        return
    previous = state_store.load(job_id)
    evidence = None if previous is None else previous.dispatch_handoff
    if evidence is None or evidence.state != INTENT or evidence.reason != 'adapter_poll':
        return
    state_store.save(replace(previous, dispatch_handoff=evidence_for(submission, now=now)))


def with_reliability_state(runtime_state: dict[str, object], source_state: dict[str, object]) -> dict[str, object]:
    reliability_state = {
        key: value
        for key, value in dict(source_state).items()
        if str(key).startswith('reliability_')
    }
    if not reliability_state:
        return runtime_state
    return {**runtime_state, **reliability_state}


def filter_pending_items(persisted: PersistedExecutionState) -> tuple:
    if not persisted.pending_items or not persisted.applied_event_seqs:
        return tuple(persisted.pending_items)
    applied = set(persisted.applied_event_seqs)
    return tuple(item for item in persisted.pending_items if (item.cursor.event_seq or -1) not in applied)


def persist_cleanup(service, submission) -> None:
    """Record, before its execution state is removed, the provider-side cleanup a submission still owes.

    The record outlives the daemon: the adapter that owes the cleanup removes it once the provider
    confirmed it (``release_settled``, ``retry_releases``, or a later daemon's ``retry_releases``).
    Replaying it never resubmits a task or changes a job's outcome.
    """
    if submission is None or service._state_store is None:
        return
    adapter = service._registry.get(submission.provider)
    intent = getattr(adapter, 'cleanup_intent', None) if adapter is not None else None
    cleanup = intent(submission) if callable(intent) else None
    if cleanup:
        service._state_store.save_cleanup(
            dict(job_id=submission.job_id, provider=submission.provider, cleanup=cleanup))


def forget_cleanup(service, job_id: str) -> None:
    """The provider confirmed the cleanup this job's record described."""
    store = getattr(service, '_state_store', None)
    if store is not None:
        store.remove_cleanup(job_id)


def release_settled(service, submission) -> None:
    """Tell the adapter that a terminal result for this submission is durable.

    The adapter frees what it still holds for the job. Whatever it could not free stays recorded
    (``persist_cleanup``) and ``retry_releases`` asks again later.
    """
    if submission is None:
        return
    adapter = service._registry.get(submission.provider)
    release = getattr(adapter, 'settled', None) if adapter is not None else None
    # Only an adapter that releases provider-side state holds a record to forget.
    if callable(release) and _confirmed(service, submission, 'settled'):
        forget_cleanup(service, submission.job_id)


def _confirmed(service, submission, method: str) -> bool:
    """False only when the adapter reports that it still owes the cleanup for this submission."""
    adapter = service._registry.get(submission.provider)
    call = getattr(adapter, method, None) if adapter is not None else None
    if not callable(call):
        return True
    try:
        return call(submission) is not False
    except Exception:
        return False


def retry_releases(service) -> None:
    """Ask every adapter again for provider-side cleanup it could not finish earlier."""
    if getattr(service, '_residency', None) is None:
        return
    _adopt_persisted_cleanup(service)
    adapters = getattr(service._registry, 'adapters', None)
    for adapter in adapters() if callable(adapters) else ():
        retry = getattr(adapter, 'retry_settled', None)
        if not callable(retry):
            continue
        try:
            confirmed = retry()
        except Exception:
            continue
        for job_id in confirmed if isinstance(confirmed, tuple) else ():
            forget_cleanup(service, job_id)


def _adopt_persisted_cleanup(service) -> None:
    """Once per daemon: hand every persisted cleanup intent back to the adapter that owes it."""
    store = service._state_store
    if getattr(service, '_cleanup_adopted', True) or store is None:
        return
    service._cleanup_adopted = True
    for record in store.list_cleanup():
        if not isinstance(record, dict) or not isinstance(record.get('job_id'), str) or not record['job_id']:
            continue
        adapter = service._registry.get(str(record.get('provider') or ''))
        adopt = getattr(adapter, 'adopt_cleanup', None) if adapter is not None else None
        if not callable(adopt) or adopt(record.get('cleanup')) is not True:
            forget_cleanup(service, record['job_id'])  # no adapter owes this cleanup any more


__all__ = [
    "acknowledge",
    "acknowledge_item",
    "filter_pending_items",
    "forget_cleanup",
    "persist_cleanup",
    "persist_poll_intent",
    "persist_start_intent",
    "persist_submission",
    "release_settled",
    "retry_releases",
    "settle_poll_intent",
    "with_reliability_state",
]
