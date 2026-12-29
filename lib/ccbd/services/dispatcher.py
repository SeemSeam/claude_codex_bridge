from __future__ import annotations

from threading import RLock

from .dispatcher_runtime import (
    DispatcherState,
    build_last_restore_report,
    cancel_job,
    cancel_with_decision,
    cleanup_stale_execution_states,
    comms_recover,
    complete_job,
    get_job,
    latest_for_agent,
    poll_completion_updates,
    prepare_reply_deliveries,
    repair_callback_edges,
    restore_running_jobs,
    submit_jobs,
    terminate_nonterminal_jobs,
    tick_jobs,
)
from .dispatcher_runtime.active_followups import replay_accepted_followups, request_active_followup
from .dispatcher_runtime.admission import commit_reply, recover_admission
from .dispatcher_runtime.residency import ResidencyCoordinator
from .dispatcher_runtime.facade import DispatcherFacadeMixin
from .dispatcher_runtime.facade_state import DispatcherRuntimeState, DispatcherRuntimeStateMixin
from ccbd.api_models import (
    CancelReceipt,
    JobRecord,
    JobStatus,
    MessageEnvelope,
    SubmitReceipt,
)
from ccbd.models import CcbdRestoreEntry, CcbdRestoreReport
from ccbd.system import utc_now
from completion.models import CompletionDecision
from completion.tracker import CompletionTrackerService
from jobs.store import JobEventStore, JobStore, SubmissionStore
from ccbd.active_followups import ActiveFollowupStore
from message_bureau import MessageBureauControlService, MessageBureauFacade
from provider_core.catalog import ProviderCatalog, build_default_provider_catalog
from storage.paths import PathLayout

from .dispatcher_runtime.artifact_maintenance import sweep_text_artifacts_if_due
from .registry import AgentRegistry
from .snapshot_writer import SnapshotWriter

_TERMINAL_EVENT_BY_STATUS = {
    JobStatus.COMPLETED: 'job_completed',
    JobStatus.CANCELLED: 'job_cancelled',
    JobStatus.FAILED: 'job_failed',
    JobStatus.INCOMPLETE: 'job_incomplete',
}


class DispatchError(RuntimeError):
    pass


class DispatchRejectedError(DispatchError):
    pass


class JobDispatcher(DispatcherRuntimeStateMixin, DispatcherFacadeMixin):
    def __init__(
        self,
        layout: PathLayout,
        config,
        registry: AgentRegistry,
        *,
        runtime_service=None,
        execution_service=None,
        auto_reply_delivery_on_complete: bool = False,
        require_actionable_runtime_binding_for_execution: bool = False,
        completion_tracker: CompletionTrackerService | None = None,
        provider_catalog: ProviderCatalog | None = None,
        job_store: JobStore | None = None,
        event_store: JobEventStore | None = None,
        active_followup_store: ActiveFollowupStore | None = None,
        submission_store: SubmissionStore | None = None,
        message_bureau: MessageBureauFacade | None = None,
        message_bureau_control: MessageBureauControlService | None = None,
        snapshot_writer: SnapshotWriter | None = None,
        timing_sink=None,
        agent_lifecycle_bridge=None,
        runtime_transition_lock=None,
        clock=utc_now,
    ) -> None:
        self._runtime_state = DispatcherRuntimeState(
            layout=layout,
            config=config,
            registry=registry,
            runtime_service=runtime_service,
            execution_service=execution_service,
            auto_reply_delivery_on_complete=bool(auto_reply_delivery_on_complete),
            require_actionable_runtime_binding_for_execution=bool(
                require_actionable_runtime_binding_for_execution
            ),
            provider_catalog=provider_catalog or build_default_provider_catalog(),
            completion_tracker=completion_tracker,
            job_store=job_store or JobStore(layout),
            event_store=event_store or JobEventStore(layout),
            active_followup_store=active_followup_store or ActiveFollowupStore(layout),
            submission_store=submission_store or SubmissionStore(layout),
            message_bureau=message_bureau or MessageBureauFacade(layout, config=config, clock=clock),
            message_bureau_control=message_bureau_control or MessageBureauControlService(layout, config, clock=clock),
            snapshot_writer=snapshot_writer or SnapshotWriter(layout),
            clock=clock,
            state=DispatcherState(config.agents),
            dispatch_error=DispatchError,
            dispatch_rejected_error=DispatchRejectedError,
            terminal_event_by_status=_TERMINAL_EVENT_BY_STATUS,
            running_status=JobStatus.RUNNING,
            chain_transition_lock=RLock(),
            timing_sink=timing_sink,
            last_restore_entries=(),
            last_restore_generated_at=None,
        )
        self._agent_lifecycle_bridge = agent_lifecycle_bridge
        self._runtime_transition_lock = runtime_transition_lock
        self._terminal_stack = None  # Owned only by an active transition under the chain lock.
        self._reply_projection_pending = False
        self._rebuild_state()
        self._residency = ResidencyCoordinator(self)
        bind_residency = getattr(execution_service, 'bind_residency', None)
        if callable(bind_residency):
            # Worker-routed execution adapters ask this coordinator which Agent's jobs a worker takes.
            bind_residency(self._residency, layout.ccbd_lease_path)
        bind_recovery = getattr(runtime_service, 'bind_recovery_dispatcher', None)
        if callable(bind_recovery):
            # The successor of a crashed OMP Worker pane is verified through this dispatcher's residency.
            bind_recovery(self)
        self._message_bureau._commit_reply = lambda reply, event: commit_reply(self, reply, event)
        cleanup_stale_execution_states(self)

    def submit(self, request: MessageEnvelope) -> SubmitReceipt:
        with self._chain_transition_lock:
            return submit_jobs(self, request)

    def tick(self) -> tuple[JobRecord, ...]:
        with self._chain_transition_lock:
            recover_admission(self)
        sweep_text_artifacts_if_due(self)
        repair_callback_edges(self)
        prepare_reply_deliveries(self)
        self._residency.reconcile()
        return tick_jobs(self)

    def disable_auto_reply_delivery(self) -> None:
        self._runtime_state.auto_reply_delivery_on_complete = False

    def complete(self, job_id: str, decision: CompletionDecision) -> JobRecord:
        return complete_job(self, job_id, decision)

    def cancel(self, job_id: str, *, record_reply: bool = True) -> CancelReceipt:
        return cancel_job(self, job_id, record_reply=record_reply)

    def followup(self, job_id: str, message: str) -> dict[str, object]:
        return request_active_followup(self, job_id, message)

    def _cancel_with_decision(
        self,
        current: JobRecord,
        cancelled_at: str,
        reply: str,
        snapshot,
        *,
        record_reply: bool = True,
    ) -> CancelReceipt:
        return cancel_with_decision(self, current, cancelled_at, reply, snapshot, record_reply=record_reply)

    def comms_recover(self, payload: dict | str) -> dict[str, object]:
        return comms_recover(self, payload)

    def get(self, job_id: str) -> JobRecord | None:
        return get_job(self, job_id)

    def get_snapshot(self, job_id: str):
        return self._snapshot_writer.load(job_id)

    def latest_for_agent(self, agent_name: str) -> JobRecord | None:
        return latest_for_agent(self, agent_name)

    def poll_completions(self) -> tuple[JobRecord, ...]:
        return poll_completion_updates(self)

    def restore_running_jobs(self) -> tuple[JobRecord, ...]:
        with self._chain_transition_lock:
            recover_admission(self)
        restored = restore_running_jobs(self)
        replay_accepted_followups(self)
        return restored

    def terminate_nonterminal_jobs(self, *, shutdown_reason: str, forced: bool) -> tuple[JobRecord, ...]:
        return terminate_nonterminal_jobs(self, shutdown_reason=shutdown_reason, forced=forced)

    def last_restore_report(self, *, project_id: str) -> CcbdRestoreReport:
        return build_last_restore_report(self, project_id=project_id)


__all__ = ['JobDispatcher']
