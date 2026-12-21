from __future__ import annotations

from ccbd.api_models import JobRecord, JobStatus, SubmissionRecord, SubmitReceipt, TargetKind
from message_bureau.facade_recording_submission import prepare_submission

from .admission import Admission
from .callbacks import prepare_callback_edge, register_callback_edge
from .submission_models import _JobDraft, _SubmissionPlan


def _pending_status(dispatcher, *, target_kind: TargetKind, target_name: str) -> JobStatus:
    if dispatcher._state.has_outstanding_for(target_kind, target_name):
        return JobStatus.QUEUED
    return JobStatus.ACCEPTED


def _build_job_record(
    dispatcher,
    draft: _JobDraft,
    *,
    job_id: str,
    submission_id: str | None,
    accepted_at: str,
) -> tuple[JobRecord, JobStatus]:
    status = _pending_status(
        dispatcher,
        target_kind=draft.target_kind,
        target_name=draft.target_name,
    )
    return (
        JobRecord(
            job_id=job_id,
            submission_id=submission_id,
            agent_name=draft.agent_name,
            provider=draft.provider,
            provider_instance=draft.provider_instance,
            provider_options=draft.provider_options,
            workspace_path=draft.workspace_path,
            target_kind=draft.target_kind,
            target_name=draft.target_name,
            request=draft.request,
            status=status,
            terminal_decision=None,
            cancel_requested_at=None,
            created_at=accepted_at,
            updated_at=accepted_at,
        ),
        status,
    )


def _submit_plan(dispatcher, plan: _SubmissionPlan, *, accepted_at: str, identity=None) -> tuple[SubmitReceipt, str]:
    jobs = tuple(
        _build_job_record(dispatcher, draft, job_id=dispatcher._new_id('job'),
                          submission_id=plan.submission_id, accepted_at=accepted_at)[0]
        for draft in plan.drafts
    )
    projection = prepare_submission(
        dispatcher._message_bureau, plan.request, jobs, submission_id=plan.submission_id,
        accepted_at=accepted_at, origin_message_id=plan.origin_message_id,
    )
    message_id = projection.message.message_id
    edge = prepare_callback_edge(dispatcher, request=plan.request, jobs=jobs,
                                 message_id=message_id, accepted_at=accepted_at)
    submission = None

    if plan.submission_id is not None:
        submission = SubmissionRecord(
            submission_id=plan.submission_id, project_id=plan.project_id,
            from_actor=plan.from_actor, target_scope=plan.target_scope or 'all', task_id=plan.task_id,
            job_ids=[job.job_id for job in jobs], created_at=accepted_at, updated_at=accepted_at,
        )
    admission = Admission(jobs, projection=projection, submission=submission, edge=edge, identity=identity)
    admission.prepare(dispatcher)
    return admission.receipt(), message_id


def _append_submission_job(dispatcher, submission_id: str | None, *, job_id: str, updated_at: str) -> None:
    if not submission_id:
        return
    current = dispatcher._submission_store.get_latest(submission_id)
    if current is None:
        return
    job_ids = list(current.job_ids)
    if job_id in job_ids:
        return
    job_ids.append(job_id)
    dispatcher._submission_store.append(
        SubmissionRecord(
            submission_id=current.submission_id,
            project_id=current.project_id,
            from_actor=current.from_actor,
            target_scope=current.target_scope,
            task_id=current.task_id,
            job_ids=job_ids,
            created_at=current.created_at,
            updated_at=updated_at,
        )
    )


__all__ = [
    '_append_submission_job',
    '_build_job_record',
    '_submit_plan',
]
