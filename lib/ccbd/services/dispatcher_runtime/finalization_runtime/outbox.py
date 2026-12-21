"""Finish an interrupted terminal transition before admitting more work.

The chain lock serializes transitions. A parent cancellation can itself cancel
its queued continuation, so the single durable outbox is a small LIFO stack.
Retry, reply and continuation admissions have their own write-ahead slot and
are recovered first. Neither file is a second scheduling queue.
"""
from __future__ import annotations

from contextlib import contextmanager

from completion.snapshot_store import _decision_from_record
from jobs.store import _job_record_from_record
from storage.atomic import _fsync_directory, atomic_write_json

from ..admission import _binding, _digest, _flush, _read, recover_admission
from ..completion import build_terminal_state
from ..records import append_event, append_job, get_job
from ..runtime_state import sync_runtime


def _path(dispatcher):
    return dispatcher._layout.ccbd_dir / 'pending-terminal.json'


def _check(dispatcher):
    check = getattr(dispatcher, '_startup_authority_check', None)
    if check:
        check()


def _save(dispatcher, entries):
    _check(dispatcher)
    path = _path(dispatcher)
    if entries:
        record = {'version': 1, 'entries': entries}
        atomic_write_json(path, {'record': record, 'checksum': _digest(record)})
    else:
        path.unlink()
        _fsync_directory(path.parent)


@contextmanager
def pending_terminal(dispatcher):
    recover_admission(dispatcher)
    stack = dispatcher._terminal_stack
    outer = stack is None
    if outer:
        stack = dispatcher._terminal_stack = []
    depth = len(stack)
    try:
        yield
        if len(stack) > depth:
            _commit(dispatcher, stack)
    finally:
        del stack[depth:]
        if outer:
            dispatcher._terminal_stack = None


def prepare_terminal(dispatcher, job, *, cancellation, record_reply):
    stack = dispatcher._terminal_stack
    if stack is None:
        # Standalone persistence has no active owner; the next tick must resume it.
        recover_admission(dispatcher)
        stack = []
    stack.append({'job': job.to_record(), 'binding': _binding(dispatcher, (job,)),
                  'cancellation': cancellation, 'record_reply': record_reply})
    _save(dispatcher, stack)


def _commit(dispatcher, stack):
    layout = dispatcher._layout
    job = stack[-1]['job']
    target = job['target_kind'], job['target_name']
    paths = {layout.target_jobs_path(*target), layout.target_events_path(*target)}
    if job['target_kind'] == 'agent' and dispatcher._message_bureau is not None:
        paths.update((layout.ccbd_messages_path, layout.ccbd_attempts_path,
                      layout.agent_inbox_path(job['agent_name'])))
    if layout.ccbd_callback_edges_path.exists():
        paths.add(layout.ccbd_callback_edges_path)
    _flush(paths)
    stack.pop()
    _save(dispatcher, stack)


def recover_terminals(dispatcher):
    journal = _read(_path(dispatcher))
    if journal is None:
        return
    _check(dispatcher)
    record = journal.get('record')
    if (not isinstance(record, dict) or record.get('version') != 1 or not record.get('entries')
            or journal.get('checksum') != _digest(record)):
        raise dispatcher._dispatch_error('invalid terminal journal')
    stack = dispatcher._terminal_stack = record['entries']
    try:
        while stack:
            entry = stack[-1]
            job = _job_record_from_record(entry['job'])
            if entry['binding'] != _binding(dispatcher, (job,)):
                raise dispatcher._dispatch_error('terminal blocked: project or target configuration changed')
            _resume(dispatcher, job, entry)
            _commit(dispatcher, stack)
    finally:
        dispatcher._terminal_stack = None


def _resume(dispatcher, frozen, entry):
    from ..reply_delivery import resolve_reply_delivery_terminal
    current = get_job(dispatcher, frozen.job_id)
    if (current is None or current.agent_name != frozen.agent_name or current.created_at != frozen.created_at
            or current.request != frozen.request or current.provider != frozen.provider):
        raise dispatcher._dispatch_error('terminal job identity changed')
    finished = frozen.updated_at
    if current.status in dispatcher._terminal_event_by_status:
        if current.status != frozen.status or current.updated_at != finished:
            raise dispatcher._dispatch_error('conflicting terminal job')
        job = current  # A derived notice or delegated decision can already be durable.
    else:
        job = frozen
        append_job(dispatcher, job)
    decision = _decision_from_record(job.terminal_decision)
    snapshot = dispatcher._snapshot_writer.load(job.job_id)
    if dispatcher._completion_tracker is not None:
        dispatcher._completion_tracker.finish(job.job_id)
    dispatcher._snapshot_writer.write_completion(
        job_id=job.job_id, agent_name=job.agent_name, profile_family=dispatcher._profile_family_for_job(job),
        state=build_terminal_state(decision, snapshot.state if snapshot else None),
        decision=decision, updated_at=finished,
    )
    events = dispatcher._event_store.read_since_target(job.target_kind, job.target_name)[1]
    seen = {event.type for event in events if event.job_id == job.job_id}
    for kind, payload in (('completion_terminal', frozen.terminal_decision),
                          (dispatcher._terminal_event_by_status[job.status], {'status': job.status.value})):
        if kind not in seen:
            append_event(dispatcher, job, kind, payload, timestamp=finished)
    dispatcher._state.remove_queued_for(job.target_kind, job.target_name, job.job_id)
    dispatcher._state.clear_active_for(job.target_kind, job.target_name, job_id=job.job_id)
    _resume_result(dispatcher, job, decision, entry, snapshot, seen)
    resolve_reply_delivery_terminal(dispatcher, job, finished_at=finished)
    if dispatcher._execution_service is not None and not entry['cancellation']:
        dispatcher._execution_service.finish(job.job_id)
    sync_runtime(dispatcher, job.agent_name)


def _resume_result(dispatcher, job, decision, entry, snapshot, seen):
    from ..callbacks import callback_child_edge, mark_callback_done, submit_callback_continuation
    from .message_bureau import record_message_bureau_cancellation, record_message_bureau_completion

    bureau = dispatcher._message_bureau
    attempt = bureau._attempt_store.get_latest_by_job_id(job.job_id)
    if attempt is None:
        return
    finished = job.updated_at
    # A committed successor owns the outcome. Other broadcast targets and
    # ordinary continuations on the same message are not retry successors.
    latest = bureau._attempt_store.get_latest_by_message_agent(attempt.message_id, job.agent_name)
    if latest and latest.job_id != job.job_id:
        successor = get_job(dispatcher, latest.job_id)
        if successor and successor.provider_options.get('retry_source_job_id') == job.job_id:
            return
    if job.terminal_decision.get('delegated'):
        from ..callbacks import mark_parent_message_waiting
        edge = bureau.callback_edge(job.terminal_decision['chain_edge_id'])
        if edge is None or edge.parent_job_id != job.job_id:
            raise dispatcher._dispatch_error('missing delegated terminal edge')
        if 'job_delegated_chain' not in seen:
            append_event(dispatcher, job, 'job_delegated_chain', {
                'edge_id': edge.edge_id, 'chain_child_job_id': edge.child_job_id,
                'chain_target_agent': edge.callback_target_agent,
            }, timestamp=finished)
        mark_parent_message_waiting(dispatcher, edge, updated_at=finished)
        return
    reply = bureau._reply_store.terminal_for_attempt(attempt.attempt_id, finished)
    if reply is not None:
        edge = callback_child_edge(dispatcher, job)
        if edge and not edge.continuation_job_id:
            submit_callback_continuation(dispatcher, edge, child_job=job, child_reply_id=reply.reply_id,
                                         decision=decision, finished_at=finished)
        mark_callback_done(dispatcher, job, finished_at=finished)
    elif entry['cancellation']:
        record_message_bureau_cancellation(dispatcher, job, decision, finished_at=finished,
                                           record_reply=entry['record_reply'])
    elif job.terminal_decision != entry['job']['terminal_decision']:
        from .message_bureau import _record_terminal_result, _should_deliver_to_caller
        _record_terminal_result(dispatcher, job, decision, finished_at=finished,
                                deliver_to_caller=_should_deliver_to_caller(job))
    else:
        record_message_bureau_completion(dispatcher, job, job, decision, finished_at=finished, prior_snapshot=snapshot)
