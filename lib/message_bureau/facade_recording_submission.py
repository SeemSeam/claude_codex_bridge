from __future__ import annotations

from dataclasses import dataclass

from ccbd.api_models import JobRecord, MessageEnvelope
from mailbox_kernel import InboundEventRecord, InboundEventStatus, InboundEventType

from .facade_recording_common import job_id_from_payload_ref, new_id
from .facade_state import next_retry_index, resolve_origin_message_id, set_message_state
from .models import AttemptRecord, AttemptState, MessageRecord, MessageState


@dataclass(frozen=True)
class SubmissionProjection:
    message: MessageRecord
    deliveries: tuple[tuple[AttemptRecord, InboundEventRecord], ...]

    def to_record(self) -> dict:
        return {
            'message': self.message.to_record(),
            'deliveries': [(attempt.to_record(), event.to_record()) for attempt, event in self.deliveries],
        }

    @classmethod
    def from_record(cls, record: dict) -> SubmissionProjection:
        return cls(MessageRecord.from_record(record['message']), tuple(
            (AttemptRecord.from_record(attempt), InboundEventRecord.from_record(event))
            for attempt, event in record['deliveries']
        ))


def record_submission(
    service,
    request: MessageEnvelope,
    jobs: tuple[JobRecord, ...],
    *,
    submission_id: str | None,
    accepted_at: str,
    origin_message_id: str | None = None,
) -> str | None:
    if not jobs:
        return None
    projection = prepare_submission(service, request, jobs, submission_id=submission_id,
                                    accepted_at=accepted_at, origin_message_id=origin_message_id)
    apply_submission(service, projection, recovering=False)
    return projection.message.message_id


def prepare_submission(service, request, jobs, *, submission_id, accepted_at, origin_message_id):
    message_id = new_id('msg')
    message = (
        MessageRecord(
            message_id=message_id,
            origin_message_id=origin_message_id or resolve_origin_message_id(service, request.reply_to),
            from_actor=request.from_actor,
            target_scope=request.delivery_scope.value,
            target_agents=tuple(job.agent_name for job in jobs),
            message_class=request.message_type,
            reply_policy={
                'mode': 'all' if len(jobs) > 1 else 'single',
                'expected_reply_count': len(jobs),
                'silence_on_success': bool(request.silence_on_success),
            },
            retry_policy={
                'mode': 'auto',
                'max_attempts': 3,
                'retryable_reasons': ['api_error', 'transport_error'],
                'retry_runtime_when_resume_supported': True,
                'retryable_runtime_reasons': ['pane_dead', 'pane_unavailable'],
            },
            priority=100,
            payload_ref=None,
            submission_id=submission_id,
            created_at=accepted_at,
            updated_at=accepted_at,
            message_state=MessageState.QUEUED,
        )
    )
    deliveries = []
    for job in jobs:
        attempt_id = new_id('att')
        attempt = (
            AttemptRecord(
                attempt_id=attempt_id,
                message_id=message_id,
                agent_name=job.agent_name,
                provider=job.provider,
                job_id=job.job_id,
                retry_index=0,
                health_snapshot_ref=None,
                started_at=accepted_at,
                updated_at=accepted_at,
                attempt_state=AttemptState.PENDING,
            )
        )
        event = (
            InboundEventRecord(
                inbound_event_id=new_id('iev'),
                agent_name=job.agent_name,
                event_type=InboundEventType.TASK_REQUEST,
                message_id=message_id,
                attempt_id=attempt_id,
                payload_ref=f'job:{job.job_id}',
                priority=100,
                status=InboundEventStatus.QUEUED,
                created_at=accepted_at,
            )
        )
        deliveries.append((attempt, event))
    return SubmissionProjection(message, tuple(deliveries))


def _append_missing(store, record, existing):
    if existing is None:
        store.append(record)
    elif existing != record:
        raise ValueError('conflicting admission record')


def apply_submission(service, projection: SubmissionProjection, *, recovering: bool) -> None:
    message = projection.message
    _append_missing(service._message_store, message,
                    service._message_store.get_latest(message.message_id) if recovering else None)
    for attempt, event in projection.deliveries:
        _append_missing(service._attempt_store, attempt,
                        service._attempt_store.get_latest_by_job_id(attempt.job_id) if recovering else None)
        _append_missing(service._inbound_store, event,
                        service._inbound_store.get_latest_for_attempt(event.agent_name, attempt.attempt_id)
                        if recovering else None)
        if recovering:
            service._mailbox_kernel.rebuild_mailbox_summary(event.agent_name, updated_at=event.created_at)
        else:
            service._mailbox_kernel.apply_incremental_summary_update(
                event.agent_name, queue_delta=1, updated_at=event.created_at,
            )


def claimable_request_job_ids(service, agent_name: str) -> tuple[str, ...]:
    event = service._mailbox_kernel.peek_next(agent_name, event_type=InboundEventType.TASK_REQUEST)
    if event is None:
        return ()
    job_id = job_id_from_payload_ref(event.payload_ref)
    if not job_id:
        return ()
    return (job_id,)


def record_retry_attempt(service, message_id: str, job: JobRecord, *, accepted_at: str) -> str:
    message = service._message_store.get_latest(message_id)
    if message is None:
        raise ValueError(f'message not found: {message_id}')
    existing = service._attempt_store.get_latest_by_job_id(job.job_id)
    if existing is not None:
        if existing.message_id != message_id:
            raise ValueError(
                f'retry job {job.job_id} is already bound to message {existing.message_id}'
            )
        if existing.attempt_state is not AttemptState.PENDING:
            return existing.attempt_id
        inbound = service._inbound_store.get_latest_for_attempt(job.agent_name, existing.attempt_id)
        if inbound is None:
            service._inbound_store.append(
                InboundEventRecord(
                    inbound_event_id=new_id('iev'),
                    agent_name=job.agent_name,
                    event_type=InboundEventType.TASK_REQUEST,
                    message_id=message_id,
                    attempt_id=existing.attempt_id,
                    payload_ref=f'job:{job.job_id}',
                    priority=100,
                    status=InboundEventStatus.QUEUED,
                    created_at=existing.started_at or accepted_at,
                )
            )
        # A process can stop after persisting the retry attempt or inbound
        # event but before updating the derived mailbox/message views. Rebuild
        # those views from durable history so replay is idempotent.
        service._mailbox_kernel.rebuild_mailbox_summary(job.agent_name, updated_at=accepted_at)
        set_message_state(service, message_id, MessageState.QUEUED, updated_at=accepted_at)
        return existing.attempt_id
    retry_index = next_retry_index(service, message_id, job.agent_name)
    attempt_id = new_id('att')
    service._attempt_store.append(
        AttemptRecord(
            attempt_id=attempt_id,
            message_id=message_id,
            agent_name=job.agent_name,
            provider=job.provider,
            job_id=job.job_id,
            retry_index=retry_index,
            health_snapshot_ref=None,
            started_at=accepted_at,
            updated_at=accepted_at,
            attempt_state=AttemptState.PENDING,
        )
    )
    service._inbound_store.append(
        InboundEventRecord(
            inbound_event_id=new_id('iev'),
            agent_name=job.agent_name,
            event_type=InboundEventType.TASK_REQUEST,
            message_id=message_id,
            attempt_id=attempt_id,
            payload_ref=f'job:{job.job_id}',
            priority=100,
            status=InboundEventStatus.QUEUED,
            created_at=accepted_at,
        )
    )
    service._mailbox_kernel.apply_incremental_summary_update(
        job.agent_name,
        queue_delta=1,
        updated_at=accepted_at,
    )
    set_message_state(service, message_id, MessageState.QUEUED, updated_at=accepted_at)
    return attempt_id


__all__ = ['claimable_request_job_ids', 'record_retry_attempt', 'record_submission']
