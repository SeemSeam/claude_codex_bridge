"""One write-ahead slot under the project's ownership and chain transition lock.

A prepared transaction must be finished before another can use the slot. Only
publish to the live dispatcher after flushing the ledgers and committing the
receipt. Reads and dispatcher construction never execute recovery.
"""
from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256
import json
import logging
import os
from pathlib import Path

from ccbd.api_models import AcceptedJobReceipt, JobRecord, JobStatus, SubmissionRecord, SubmitReceipt
from jobs.store import _job_record_from_record, _submission_record_from_record
from mailbox_kernel import InboundEventRecord, InboundEventStatus
from message_bureau import CallbackEdgeRecord, ReplyRecord
from message_bureau.facade_recording_terminal_replies import apply_reply
from message_bureau.facade_recording_submission import SubmissionProjection, apply_submission
from storage.atomic import _fsync_directory, atomic_write_json

from .records import append_event, append_job
from .runtime_state import sync_runtime


def _digest(value) -> str:
    return sha256(json.dumps(value, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def admission_identity(request):
    key = request.client_request_id
    source = 'client'
    if (not key and request.from_actor == 'user' and request.route_options.get('source') == 'mobile_gateway'
            and request.route_options.get('entry') == 'frontdesk_message_submit'):
        source = 'mobile'
        key = request.route_options.get('idempotency_key')
    if not key:
        return None
    return {'key': _digest([request.project_id, request.from_actor, source, key]),
            'digest': _digest(request.to_record())}


def _receipt_path(dispatcher, identity) -> Path:
    key = identity['key']
    if len(key) != 64 or any(c not in '0123456789abcdef' for c in key):
        raise ValueError('invalid admission identity')
    return dispatcher._layout.ccbd_dir / 'receipts' / key[:2] / f'{key}.json'


def _read(path):
    if path.is_symlink():
        raise ValueError('unsafe admission path')
    try:
        record = json.loads(path.read_text(encoding='utf-8'))
        if not isinstance(record, dict):
            raise ValueError('invalid admission record')
        return record
    except FileNotFoundError:
        return None


def previous_receipt(dispatcher, identity):
    record = _read(_receipt_path(dispatcher, identity))
    if record is None:
        return None
    if record['identity'] != identity:
        raise dispatcher._dispatch_rejected_error('client_request_id already used for a different request')
    jobs = tuple(AcceptedJobReceipt(**{**row, 'status': JobStatus(row['status'])}) for row in record['jobs'])
    return SubmitReceipt(accepted_at=jobs[0].accepted_at, jobs=jobs, submission_id=record['submission_id'])


def admission_pending(dispatcher) -> bool:
    return _slot(dispatcher).exists()


def _slot(dispatcher):
    return dispatcher._layout.ccbd_dir / 'pending-admission.json'


def _binding(dispatcher, jobs):
    return _digest([dispatcher._layout.project_id, *(
        dispatcher._registry.spec_for(job.agent_name).to_record() for job in jobs
    )])


@dataclass(frozen=True)
class Admission:
    jobs: tuple[JobRecord, ...]
    projection: SubmissionProjection | None = None
    submission: SubmissionRecord | None = None
    edge: CallbackEdgeRecord | None = None
    identity: dict | None = None
    retry_message_id: str | None = None
    continuation: bool = False
    reply_delivery: dict | None = None

    def receipt(self):
        return SubmitReceipt(
            accepted_at=self.jobs[0].created_at,
            submission_id=self.jobs[0].submission_id,
            jobs=tuple(AcceptedJobReceipt(job.job_id, job.agent_name, job.status, job.created_at,
                                          job.target_kind, job.target_name, job.provider_instance)
                       for job in self.jobs),
        )

    def prepare(self, dispatcher):
        if self.identity and previous_receipt(dispatcher, self.identity) is not None:
            raise dispatcher._dispatch_error('admission already committed under a different handoff')
        record = {
            'version': 1, 'binding': _binding(dispatcher, self.jobs),
            'jobs': [job.to_record() for job in self.jobs],
            'projection': self.projection.to_record() if self.projection else None,
            'submission': self.submission.to_record() if self.submission else None,
            'edge': self.edge.to_record() if self.edge else None,
            'identity': self.identity, 'retry_message_id': self.retry_message_id,
            'continuation': self.continuation,
            'reply_delivery': self.reply_delivery,
        }
        _prepare_slot(dispatcher, record)
        return self.commit(dispatcher, recovering=False)

    def commit(self, dispatcher, *, recovering):
        from .submission_recording import _append_submission_job, register_callback_edge

        bureau = dispatcher._message_bureau
        layout = dispatcher._layout
        paths = {layout.ccbd_messages_path, layout.ccbd_attempts_path}
        first = self.jobs[0]
        for job in self.jobs:
            _persist_job(dispatcher, job, recovering=recovering, continuation=self.continuation)
            paths.update((layout.target_jobs_path(job.target_kind, job.target_name),
                          layout.target_events_path(job.target_kind, job.target_name),
                          layout.agent_inbox_path(job.agent_name)))
        attempt_id = None
        if self.reply_delivery:
            from .reply_delivery_runtime.preparation_message import apply_reply_delivery
            apply_reply_delivery(dispatcher, first, self.reply_delivery, recovering=recovering)
        elif self.retry_message_id:
            attempt_id = bureau.record_retry_attempt(self.retry_message_id, first, accepted_at=first.created_at)
            parent = bureau._message_store.get_latest(self.retry_message_id)
            if parent.submission_id:
                _append_submission_job(dispatcher, parent.submission_id, job_id=first.job_id, updated_at=first.created_at)
                paths.add(layout.ccbd_submissions_path)
        else:
            if self.submission:
                current = dispatcher._submission_store.get_latest(self.submission.submission_id) if recovering else None
                if current is None:
                    dispatcher._submission_store.append(self.submission)
                elif current != self.submission:
                    raise dispatcher._dispatch_error('conflicting broadcast admission')
                paths.add(layout.ccbd_submissions_path)
            apply_submission(bureau, self.projection, recovering=recovering)
            if self.edge:
                register_callback_edge(dispatcher, edge=self.edge, child=first, recovering=recovering)
                paths.add(layout.ccbd_callback_edges_path)
        _flush(paths)
        check = getattr(dispatcher, '_startup_authority_check', None)
        if check:
            check()
        if self.identity:
            receipt = self.receipt()
            atomic_write_json(_receipt_path(dispatcher, self.identity), {
                'identity': self.identity, 'submission_id': receipt.submission_id,
                'jobs': [job.to_record() for job in receipt.jobs],
            })
        _slot(dispatcher).unlink()
        # The queue is a projection, not another source of truth. Publish all
        # targets before refreshing runtime views, even if a view write fails.
        for job in self.jobs:
            state = dispatcher._state
            state.record(job)
            if not recovering or job.job_id not in state.queued_items_for(job.target_kind, job.target_name):
                state.enqueue_for(job.target_kind, job.target_name, job.job_id)
        _fsync_directory(layout.ccbd_dir)
        for job in self.jobs:
            dispatcher._residency.notify(job.agent_name)
            try:
                sync_runtime(dispatcher, job.agent_name)
            except (OSError, RuntimeError):
                logging.getLogger(__name__).warning('Runtime queue view refresh failed after admission', exc_info=True)
        return attempt_id


def _prepare_slot(dispatcher, record):
    path = _slot(dispatcher)
    if path.exists() or path.is_symlink():
        raise dispatcher._dispatch_error('unfinished admission requires recovery')
    atomic_write_json(path, {'record': record, 'checksum': _digest(record)})


def _reply_binding(dispatcher, reply, event):
    # A removed parent still owns the historical attempt and its failure
    # notice. It is not a destination; any actual mailbox must remain bound.
    if reply.diagnostics.get('chain_failure') and reply.agent_name not in dispatcher._config.agents:
        caller = dispatcher._registry.spec_for(event.agent_name).to_record() if event is not None else None
        return _digest([dispatcher._layout.project_id, {'removed_parent': reply.agent_name}, caller])
    agents = [reply.agent_name]
    if event is not None:
        agents.append(event.agent_name)
    return _digest([dispatcher._layout.project_id, *(
        dispatcher._registry.spec_for(name).to_record() for name in agents
    )])


def commit_reply(dispatcher, reply, event):
    with dispatcher._chain_transition_lock:
        _prepare_slot(dispatcher, {
            'version': 1, 'binding': _reply_binding(dispatcher, reply, event),
            'reply': reply.to_record(), 'event': event.to_record() if event else None,
        })
        _apply_reply(dispatcher, reply, event, recovering=False)


def _apply_reply(dispatcher, reply, event, *, recovering):
    layout = dispatcher._layout
    apply_reply(dispatcher._message_bureau, reply, event, recovering=recovering)
    paths = {layout.ccbd_replies_path, layout.ccbd_messages_path, layout.ccbd_attempts_path,
             layout.agent_jobs_path(reply.agent_name)}
    if event is not None:
        paths.add(layout.agent_inbox_path(event.agent_name))
    _flush(paths)
    check = getattr(dispatcher, '_startup_authority_check', None)
    if check:
        check()
    _slot(dispatcher).unlink()
    _fsync_directory(layout.ccbd_dir)
    if event is not None and event.status is InboundEventStatus.QUEUED:
        dispatcher._reply_projection_pending = True
        dispatcher._residency.notify(event.agent_name)


def _flush(paths):
    for path in paths:
        with path.open('rb+') as handle:
            os.fsync(handle.fileno())
    for directory in {path.parent for path in paths}:
        _fsync_directory(directory)


def _persist_job(dispatcher, job, *, recovering, continuation):
    existing = dispatcher._job_store.get_latest_target(job.target_kind, job.target_name, job.job_id) if recovering else None
    if existing is None:
        append_job(dispatcher, job)
    elif existing != job:
        raise dispatcher._dispatch_error('conflicting job admission')
    event_type = 'job_accepted' if job.status is JobStatus.ACCEPTED else 'job_queued'
    if recovering and any(event.job_id == job.job_id and event.type == event_type
                          for event in dispatcher._event_store.read_since_target(job.target_kind, job.target_name)[1]):
        return
    payload = {'status': job.status.value}
    if continuation:
        payload['chain_continuation'] = True
    append_event(dispatcher, job, event_type, payload, timestamp=job.created_at)


def recover_admission(dispatcher):
    _recover_slot(dispatcher)
    if getattr(dispatcher, '_terminal_stack', None) is None:
        from .finalization_runtime.outbox import recover_terminals
        recover_terminals(dispatcher)


def _recover_slot(dispatcher):
    journal = _read(_slot(dispatcher))
    if journal is None:
        return
    check = getattr(dispatcher, '_startup_authority_check', None)
    if check:
        check()
    record = journal.get('record')
    if not isinstance(record, dict) or journal.get('checksum') != _digest(record) or record.get('version') != 1:
        raise dispatcher._dispatch_error('invalid admission journal')
    if 'reply' in record:
        reply = ReplyRecord.from_record(record['reply'])
        event = InboundEventRecord.from_record(record['event']) if record['event'] else None
        if record['binding'] != _reply_binding(dispatcher, reply, event):
            raise dispatcher._dispatch_error('reply blocked: project or target configuration changed')
        _apply_reply(dispatcher, reply, event, recovering=True)
        return
    jobs = tuple(_job_record_from_record(row) for row in record['jobs'])
    if _binding(dispatcher, jobs) != record['binding']:
        raise dispatcher._dispatch_error('admission blocked: project or target configuration changed')
    from .submission_service import _validate_request_body_artifact
    for job in jobs:
        if job.request.body_artifact:
            _validate_request_body_artifact(dispatcher, job.request)
    admission = Admission(
        jobs=jobs, identity=record['identity'], retry_message_id=record['retry_message_id'],
        continuation=record['continuation'],
        reply_delivery=record.get('reply_delivery'),
        projection=SubmissionProjection.from_record(record['projection']) if record['projection'] else None,
        submission=_submission_record_from_record(record['submission']) if record['submission'] else None,
        edge=CallbackEdgeRecord.from_record(record['edge']) if record['edge'] else None,
    )
    if admission.edge:
        edge = admission.edge
        parent = dispatcher.get(edge.parent_job_id)
        if (dispatcher._state.active_job(edge.parent_agent) != edge.parent_job_id
                or parent is None or parent.cancel_requested_at is not None):
            raise dispatcher._dispatch_error('admission blocked: chain parent changed')
    if admission.continuation:
        edge = dispatcher._message_bureau.callback_edge(jobs[0].request.route_options['chain_edge_id'])
        if (not edge or edge.state.value not in {'child_completed', 'continuation_submitted'}
                or edge.parent_message_id != admission.retry_message_id
                or edge.parent_job_id != jobs[0].request.route_options['chain_parent_job_id']
                or edge.callback_target_agent != jobs[0].agent_name
                or (edge.continuation_job_id and edge.continuation_job_id != jobs[0].job_id)):
            raise dispatcher._dispatch_error('admission blocked: continuation authority changed')
    admission.commit(dispatcher, recovering=True)
