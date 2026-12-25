from __future__ import annotations

from collections.abc import Mapping
from threading import RLock

from ccbd.api_models import JobRecord
from completion.models import CompletionDecision
from fault_injection import FaultInjectionService

from .base import ProviderRuntimeContext, ProviderSubmission
from .common import interrupt_and_clear_runtime_target
from .followups import (
    ActiveFollowupCapability,
    ActiveFollowupRequest,
    ActiveFollowupResult,
    unsupported_active_followup_capability,
)
from .registry import ProviderExecutionRegistry
from .service_runtime import (
    ExecutionRestoreResult,
    ExecutionUpdate,
    acknowledge,
    acknowledge_item,
    active_runtime_snapshots,
    forget_cleanup,
    persist_cleanup,
    persist_submission,
    persist_start_intent,
    poll_updates,
    release_settled,
    restore_submission,
)
from .dispatch_handoff import DispatchHandoffEvidence, handoff_evidence_of
from .service_state import ExecutionServiceRuntimeState, ExecutionServiceStateMixin
from .state_store import ExecutionStateStore


class StartRevoked(Exception):
    """A dispatcher reservation was cancelled before start could commit."""


class ExecutionService(ExecutionServiceStateMixin):
    def __init__(
        self,
        registry: ProviderExecutionRegistry,
        *,
        clock,
        state_store: ExecutionStateStore | None = None,
        fault_injection: FaultInjectionService | None = None,
    ) -> None:
        self._runtime_state = ExecutionServiceRuntimeState(
            registry=registry,
            clock=clock,
            state_store=state_store,
            fault_injection=fault_injection,
            active={},
            starting={},
            runtime_contexts={},
            pending_replays={},
            active_transition_lock=RLock(),
        )
        self._draft_guards = {}
        self._polling = {}
        self._residency = None
        self._cleanup_adopted = False

    def bind_residency(self, coordinator, lease_path=None) -> None:
        """Publish the dispatcher's residency coordinator to the adapters that route worker jobs.

        Until a dispatcher is bound, no job is ever handed to a residency worker.
        """
        from .residency_route import ResidencyRoute

        self._residency = ResidencyRoute(coordinator, lease_path)
        adapters = getattr(self._registry, 'adapters', None)
        for adapter in adapters() if callable(adapters) else ():
            bind = getattr(adapter, 'bind_route', None)
            if callable(bind):
                bind(self._residency)

    def _settled_state(self, job_id: str):
        """The submission of a terminal result left on disk by this or an earlier daemon, if any."""
        if self._residency is None or self._state_store is None:
            return None
        try:
            persisted = self._state_store.load(job_id)
        except (OSError, ValueError):
            return None
        if persisted is not None and persisted.pending_decision is not None:
            return persisted.submission
        return None

    def draft_allows_start(self, job, *, runtime_context) -> bool:
        from .draft_guard import DraftGuard, resolve_job_target
        previous = self._draft_guards.get(job.agent_name)
        guard = previous[1] if previous and previous[0] == job.job_id else DraftGuard()
        self._draft_guards[job.agent_name] = (job.job_id, guard)
        try:
            target = resolve_job_target(job, runtime_context)
        except Exception:
            guard.reset('binding_unavailable')
            return False
        if target is None:
            self._draft_guards.pop(job.agent_name, None)
            return True
        allowed = guard.allows(target)
        if allowed:
            self._draft_guards.pop(job.agent_name, None)
        return allowed

    def draft_wait_snapshot(self, agent_name: str, job_id: str) -> dict:
        """Cached pre-claim evidence only: observers must never inspect/clear input."""
        from .draft_guard import WAIT_SECONDS
        record = self._draft_guards.get(agent_name)
        if record is None or record[0] != job_id:
            return {}
        guard = record[1]
        return {'job_id': job_id, 'reason': guard.reason,
                'wait_seconds': WAIT_SECONDS,
                'elapsed_seconds': max(0.0, guard.clock() - guard.since) if guard.since is not None else None,
                'clear_attempted': guard.clear_attempted}

    def delivery_wait_snapshot(self, agent_name: str, *, active_job_id: str | None,
                               queued_job_id: str | None) -> dict:
        """Report cached delivery evidence for the job that owns the next send."""
        if active_job_id is None:
            return self.draft_wait_snapshot(agent_name, queued_job_id) if queued_job_id else {}
        with self._active_transition_lock:
            submission = self._active.get(active_job_id)
            if submission is None or submission.agent_name != agent_name:
                return {}
            state = submission.runtime_state
            if state.get('draft_guard_pending') and state.get('prompt_sent') is False:
                return {'job_id': active_job_id, 'reason': state.get('draft_guard_reason') or 'pending'}
            if (state.get('prompt_sent') is True and state.get('delivery_state') == 'pending_anchor'
                    and not state.get('draft_guard_send_unknown')):
                return {'job_id': active_job_id, 'reason': 'waiting_for_provider_confirmation'}
        return {}

    def reserve_start(self, job_id: str) -> object:
        # Reserve before publishing RUNNING. A concurrent cancel/finish can
        # invalidate this permission even before the adapter is entered.
        token = object()
        with self._active_transition_lock:
            if job_id in self._starting or job_id in self._active:
                raise RuntimeError('provider start already in progress')
            self._starting[job_id] = token
        return token

    def release_start(self, job_id: str, token: object) -> None:
        with self._active_transition_lock:
            if self._starting.get(job_id) is token:
                del self._starting[job_id]

    def start(self, job: JobRecord, *, runtime_context: ProviderRuntimeContext | None = None,
              reservation: object | None = None) -> ProviderSubmission | None:
        start_token = object()
        with self._active_transition_lock:
            if reservation is not None:
                if self._starting.get(job.job_id) is not reservation:
                    raise StartRevoked(job.job_id)
                del self._starting[job.job_id]
            now = self._clock()
            if self._fault_injection is not None:
                injected = self._fault_injection.consume_for_job(job, now=now)
                if injected is not None:
                    items, decision = self._fault_injection.build_terminal_replay(job, injected)
                    self._runtime_contexts[job.job_id] = runtime_context
                    self._pending_replays[job.job_id] = (items, decision)
                    return None
            adapter = self._registry.get(job.provider)
            if adapter is None:
                return None
            # Durable intent precedes the call that may dispatch the prompt.
            persist_start_intent(self, job, runtime_context=runtime_context, now=now)
            self._starting[job.job_id] = start_token
        try:
            submission = adapter.start(job, context=runtime_context, now=now)
        except Exception:
            with self._active_transition_lock:
                if self._starting.get(job.job_id) is start_token:
                    self._starting.pop(job.job_id, None)
            raise
        with self._active_transition_lock:
            if self._starting.get(job.job_id) is start_token:
                self._starting.pop(job.job_id, None)
                self._active[job.job_id] = submission
                self._runtime_contexts[job.job_id] = runtime_context
                self._persist(job.job_id)
                return submission
        _cancel_submission(adapter, submission)
        if reservation is not None:
            raise StartRevoked(job.job_id)
        return None

    def dispatch_handoff_evidence(self, job_id: str) -> DispatchHandoffEvidence | None:
        """Durable handoff evidence for a job; it outlives the process that wrote it."""
        if self._state_store is None:
            return None
        with self._active_transition_lock:
            persisted = self._state_store.load(job_id)
        return None if persisted is None else handoff_evidence_of(persisted)

    def cancel(self, job_id: str) -> None:
        with self._active_transition_lock:
            self._starting.pop(job_id, None)
            submission = self._active.pop(job_id, None)
            self._runtime_contexts.pop(job_id, None)
            self._pending_replays.pop(job_id, None)
            settled = self._settled_state(job_id)
            # What the provider still owes outlives the execution state, until the adapter confirms it.
            for owed in (submission, settled):
                persist_cleanup(self, owed)
            if self._state_store is not None:
                self._state_store.remove(job_id)
        if settled is not None:
            release_settled(self, settled)
        if submission is not None:
            adapter = self._registry.get(submission.provider)
            if _cancel_submission(adapter, submission):
                forget_cleanup(self, job_id)

    def capture_cancel_evidence(self, job_id: str) -> CompletionDecision | None:
        """Best-effort provider evidence capture before destructive cancellation."""
        with self._active_transition_lock:
            submission = self._active.get(job_id)
            if submission is None:
                return None
            adapter = self._registry.get(submission.provider)
            capture = getattr(adapter, "capture_cancel_evidence", None) if adapter is not None else None
            if not callable(capture):
                return None
            try:
                evidence = capture(submission, now=self._clock())
            except Exception:
                return None
            if not isinstance(evidence, CompletionDecision):
                return None
            if not evidence.terminal or not str(evidence.reply or "").strip():
                return None
            return evidence

    def finish(self, job_id: str) -> None:
        with self._active_transition_lock:
            self._starting.pop(job_id, None)
            self._active.pop(job_id, None)
            self._runtime_contexts.pop(job_id, None)
            self._pending_replays.pop(job_id, None)
            settled = self._settled_state(job_id)
            persist_cleanup(self, settled)  # an owed acknowledgement outlives the state it came from
            if self._state_store is not None:
                self._state_store.remove(job_id)
        release_settled(self, settled)

    def acknowledge(self, job_id: str) -> None:
        with self._active_transition_lock:
            acknowledge(self, job_id)

    def acknowledge_item(self, job_id: str, *, event_seq: int | None) -> None:
        with self._active_transition_lock:
            acknowledge_item(self, job_id, event_seq=event_seq)

    def restore(self, job: JobRecord, *, runtime_context: ProviderRuntimeContext | None = None,
                defer_cleanup: bool = False, resume_unsent: bool = True) -> ExecutionRestoreResult:
        with self._active_transition_lock:
            return restore_submission(self, job, runtime_context=runtime_context,
                                      defer_cleanup=defer_cleanup, resume_unsent=resume_unsent)

    def poll(self) -> tuple[ExecutionUpdate, ...]:
        return poll_updates(self)

    def active_runtime_snapshots(self) -> tuple[dict[str, object], ...]:
        with self._active_transition_lock:
            return active_runtime_snapshots(self)

    def active_followup_capability(self, job_id: str) -> ActiveFollowupCapability:
        with self._active_transition_lock:
            submission = self._active.get(job_id)
            if submission is None:
                if job_id in self._starting:
                    return unsupported_active_followup_capability(
                        'active_submission_starting',
                        mechanism='starting_active_submission',
                    )
                persisted = self._state_store.load(job_id) if self._state_store is not None else None
                if persisted is not None and persisted.pending_decision is not None:
                    return unsupported_active_followup_capability(
                        'provider_terminal_pending',
                        mechanism='terminal_pending',
                    )
                return unsupported_active_followup_capability(
                    'active_submission_missing',
                    mechanism='missing_active_submission',
                )
            adapter = self._registry.get(submission.provider)
            capability_fn = getattr(adapter, 'active_followup_capability', None) if adapter is not None else None
            if not callable(capability_fn):
                return unsupported_active_followup_capability(
                    'provider_active_followup_unsupported',
                    diagnostics={'provider': submission.provider},
                )
            capability = capability_fn(submission)
            if not isinstance(capability, ActiveFollowupCapability):
                return unsupported_active_followup_capability(
                    'provider_active_followup_capability_invalid',
                    diagnostics={'provider': submission.provider},
                )
            return capability

    def inject_active_followup(self, request: ActiveFollowupRequest) -> ActiveFollowupResult:
        with self._active_transition_lock:
            submission = self._active.get(request.job_id)
            if submission is None:
                if request.job_id in self._starting:
                    return ActiveFollowupResult(
                        submission=None,
                        status='rejected',
                        reason='active_submission_starting',
                        mechanism='starting_active_submission',
                    )
                persisted = self._state_store.load(request.job_id) if self._state_store is not None else None
                reason = 'provider_terminal_pending' if persisted is not None and persisted.pending_decision is not None else 'active_submission_missing'
                return ActiveFollowupResult(
                    submission=None,
                    status='terminal',
                    reason=reason,
                    mechanism='missing_active_submission',
                )
            if request.job_id in self._polling and self._polling[request.job_id]:
                # A followup must not replace a deferred send's armed receipt.
                return ActiveFollowupResult(submission=submission, status='rejected',
                                            reason='active_submission_starting', mechanism='dispatch_pending')
            adapter = self._registry.get(submission.provider)
            inject_fn = getattr(adapter, 'inject_active_followup', None) if adapter is not None else None
            if not callable(inject_fn):
                return ActiveFollowupResult(
                    submission=submission,
                    status='rejected',
                    reason='provider_active_followup_unsupported',
                    mechanism='unsupported',
                )
            result = inject_fn(submission, request=request, now=self._clock())
            if not isinstance(result, ActiveFollowupResult):
                return ActiveFollowupResult(
                    submission=submission,
                    status='rejected',
                    reason='provider_active_followup_result_invalid',
                    mechanism='invalid_adapter_result',
                )
            updated = result.submission
            if updated is not None:
                if updated.job_id != submission.job_id or updated.provider != submission.provider:
                    return ActiveFollowupResult(
                        submission=submission,
                        status='rejected',
                        reason='provider_active_followup_changed_binding',
                        mechanism=result.mechanism,
                    )
                self._active[request.job_id] = updated
                self._persist(request.job_id)
            return result

    def _persist(
        self,
        job_id: str,
        *,
        pending_items: tuple = (),
        applied_event_seqs: tuple[int, ...] = (),
        pending_decision=None,
    ) -> None:
        persist_submission(
            self,
            job_id,
            pending_decision=pending_decision,
            pending_items=pending_items,
            applied_event_seqs=applied_event_seqs,
        )


def interrupt_active_submission(submission: ProviderSubmission) -> None:
    if submission.provider == 'opencode' and submission.runtime_state.get('native_v2'):
        return  # Native cancellation must go through the adapter, never pane keys.
    if submission.provider == 'omp' and (submission.runtime_state.get('reply_receipt_transport')
                                          or submission.runtime_state.get('omp_worker')):
        return  # Receipts own no turn; managed tasks are cancelled only by the authenticated worker.
    backend = submission.runtime_state.get("backend")
    pane_target = _runtime_pane_target(submission.runtime_state)
    if backend is None or pane_target is None:
        return
    interrupt_and_clear_runtime_target(backend, pane_target)


def _runtime_pane_target(runtime_state: Mapping[str, object]) -> object | None:
    pane_ref = runtime_state.get("pane_ref")
    if _complete_herdr_pane_ref(pane_ref):
        return dict(pane_ref)
    pane_id = str(runtime_state.get("pane_id") or "").strip()
    return pane_id or None


def _complete_herdr_pane_ref(value: object) -> bool:
    if not isinstance(value, Mapping):
        return False
    return (
        str(value.get("backend_impl") or "").strip() == "herdr"
        and bool(str(value.get("pane_id") or "").strip())
        and bool(str(value.get("session_name") or "").strip())
    )


def _cancel_submission(adapter, submission: ProviderSubmission) -> bool:
    """Interrupt the provider turn this submission owns.

    False when the adapter still owes provider-side cleanup for it; that cleanup then stays recorded.
    """
    if submission.provider == 'opencode' and submission.runtime_state.get('native_v2'):
        provider_cancel = getattr(adapter, 'cancel', None)
        if callable(provider_cancel):
            return provider_cancel(submission) is not False
        return True  # Native session work must never be cancelled through terminal keys.
    if submission.provider == 'omp' and submission.runtime_state.get('reply_receipt_transport'):
        return True
    if submission.runtime_state.get('draft_guard_enabled') and submission.runtime_state.get('prompt_sent') is False:
        return True  # This job owns no provider turn or composer content yet.
    provider_cancel = getattr(adapter, 'cancel', None) if adapter is not None else None
    pending = callable(provider_cancel) and provider_cancel(submission) is False
    interrupt_active_submission(submission)
    return not pending


__all__ = ["ExecutionRestoreResult", "ExecutionService", "ExecutionUpdate"]
