from dataclasses import replace
from threading import RLock
from types import MethodType

import pytest

from ccbd.api_models import JobStatus
from provider_execution import draft_guard
from provider_execution.service import ExecutionService
from test_input_draft_guard import Target
from test_unified_message_fifo import (
    HoldingExecutionService, _build_dispatcher, _ask, _active_delivery_job,
    _turn_end_decision, _empty_turn_end_decision,
)


def _guarded_dispatcher(tmp_path, monkeypatch):
    now = [0.0]
    target = Target()
    cls = draft_guard.DraftGuard
    monkeypatch.setattr(draft_guard, 'DraftGuard', lambda: cls(clock=lambda: now[0]))
    monkeypatch.setattr(draft_guard, 'resolve_job_target', lambda job, context: target if job.agent_name=='codex' else None)
    execution = HoldingExecutionService()
    execution._draft_guards = {}
    execution._active_transition_lock = RLock()
    execution.draft_allows_start = MethodType(ExecutionService.draft_allows_start, execution)
    execution.draft_wait_snapshot = MethodType(ExecutionService.draft_wait_snapshot, execution)
    execution.delivery_wait_snapshot = MethodType(ExecutionService.delivery_wait_snapshot, execution)
    ctx, dispatcher = _build_dispatcher(tmp_path/'fifo', execution=execution, clock=lambda:'2026-09-20T00:00:00Z')
    observe = target.observe
    def outside_lock():
        assert not dispatcher._chain_transition_lock._is_owned()
        return observe()
    target.observe = outside_lock
    return ctx, dispatcher, execution, target, now


def test_queue_explains_unknown_and_recovers_same_job_without_timeout_clear(tmp_path, monkeypatch):
    from cli.render_runtime.mailbox_views_runtime.queue import render_queue
    ctx, dispatcher, execution, target, now = _guarded_dispatcher(tmp_path, monkeypatch)
    target.state = 'unknown'
    first = dispatcher.submit(_ask('codex', 'claude', 'first', project_id=ctx.project_id, task_id='1')).jobs[0]
    second = dispatcher.submit(_ask('codex', 'claude', 'second', project_id=ctx.project_id, task_id='2')).jobs[0]
    dispatcher.tick()
    now[0] = 3600
    dispatcher.tick()
    payload = dispatcher.queue('codex', detail=True)
    assert payload['agent']['delivery_wait']['job_id'] == first.job_id
    assert payload['agent']['delivery_wait']['reason'] == 'unknown'
    assert payload['agent']['delivery_wait']['elapsed_seconds'] is None
    assert 'reason=unknown' in '\n'.join(render_queue(payload))
    assert not execution.started and target.clear_count == 0
    target.state = 'empty'
    dispatcher.tick()
    assert execution.started == [first.job_id]
    assert not execution.draft_wait_snapshot('codex', second.job_id)
    assert 'delivery_wait' not in dispatcher.queue('codex')['agent']


def test_queue_distinguishes_claimed_draft_and_provider_confirmation(tmp_path, monkeypatch):
    ctx, dispatcher, execution, target, _ = _guarded_dispatcher(tmp_path, monkeypatch)
    target.state = 'empty'
    job = dispatcher.submit(_ask('codex', 'user', 'request', project_id=ctx.project_id, task_id='1')).jobs[0]
    dispatcher.tick()
    submission = execution._active[job.job_id]
    for state, reason in (
        ({'prompt_sent': False, 'draft_guard_pending': True, 'draft_guard_reason': 'waiting_for_draft'},
         'waiting_for_draft'),
        ({'prompt_sent': True, 'delivery_state': 'pending_anchor'}, 'waiting_for_provider_confirmation'),
        ({'prompt_sent': True, 'delivery_state': 'accepted'}, None),
        ({'prompt_sent': True, 'delivery_state': 'pending_anchor', 'draft_guard_send_unknown': True}, None),
    ):
        execution._active[job.job_id] = replace(submission, runtime_state=state)
        wait = dispatcher.queue('codex', detail=True)['agent'].get('delivery_wait')
        assert wait == ({'job_id': job.job_id, 'reason': reason} if reason else None)


def test_binding_failure_is_visible_without_prior_successful_inspection(tmp_path, monkeypatch):
    ctx, dispatcher, execution, target, now = _guarded_dispatcher(tmp_path, monkeypatch)
    def missing(*args):
        raise ValueError('missing managed binding')
    monkeypatch.setattr(draft_guard, 'resolve_job_target', missing)
    job = dispatcher.submit(_ask('codex', 'claude', 'first', project_id=ctx.project_id, task_id='1')).jobs[0]
    dispatcher.tick()
    assert dispatcher.queue('codex')['agent']['delivery_wait']['reason'] == 'binding_unavailable'
    dispatcher.cancel(job.job_id)
    assert 'delivery_wait' not in dispatcher.queue('codex')['agent']


@pytest.mark.parametrize('reply_first', [False, True])
def test_guard_holds_fifo_head_before_running_and_keeps_ask_back_order(tmp_path, monkeypatch, reply_first):
    ctx, dispatcher, execution, target, now = _guarded_dispatcher(tmp_path, monkeypatch)
    source = dispatcher.submit(_ask('claude', 'codex', 'result producer', project_id=ctx.project_id, task_id='source')).jobs[0]
    dispatcher.tick()
    if reply_first:
        dispatcher.complete(source.job_id, _turn_end_decision(reply='BACK'))
        dispatcher.tick()
    request = dispatcher.submit(_ask('codex', 'gemini', 'ASK', project_id=ctx.project_id, task_id='ask')).jobs[0]
    if not reply_first:
        dispatcher.complete(source.job_id, _turn_end_decision(reply='BACK'))
    dispatcher.tick()
    assert execution.started == [source.job_id]
    assert dispatcher.get(request.job_id).status in {JobStatus.ACCEPTED, JobStatus.QUEUED}
    assert _active_delivery_job(dispatcher, 'codex') is None
    now[0] = 179.999
    dispatcher.tick()
    assert target.clear_count == 0
    now[0] = 3600
    dispatcher.tick()
    assert _active_delivery_job(dispatcher, 'codex') is None
    target.state = 'empty'
    dispatcher.tick()
    first = _active_delivery_job(dispatcher, 'codex')
    assert first is not None
    assert (first.request.message_type == 'reply_delivery') == reply_first
    assert target.clear_count == 0
    for _ in range(3):
        dispatcher.tick()
    assert execution.started == [source.job_id, first.job_id]
    execution.arm_turn_end(first.job_id, _empty_turn_end_decision() if reply_first else _turn_end_decision())
    dispatcher.poll_completions()
    dispatcher.tick()
    second = _active_delivery_job(dispatcher, 'codex')
    assert second.job_id != first.job_id
    assert (second.request.message_type == 'reply_delivery') != reply_first


def test_cancel_waiting_head_keeps_draft_and_next_head_waits_for_empty_editor(tmp_path, monkeypatch):
    ctx, dispatcher, execution, target, now = _guarded_dispatcher(tmp_path, monkeypatch)
    first = dispatcher.submit(_ask('codex', 'claude', 'first', project_id=ctx.project_id, task_id='1')).jobs[0]
    second = dispatcher.submit(_ask('codex', 'claude', 'second', project_id=ctx.project_id, task_id='2')).jobs[0]
    dispatcher.tick()
    now[0] = 179
    dispatcher.cancel(first.job_id)
    dispatcher.tick()
    now[0] = 180
    dispatcher.tick()
    assert not execution.started and target.clear_count == 0
    assert dispatcher.get(second.job_id).status is JobStatus.QUEUED
    now[0] = 3600
    dispatcher.tick()
    assert not execution.started
    assert dispatcher.queue('codex')['agent']['delivery_wait']['elapsed_seconds'] == 3600 - 179
    target.state = 'empty'
    dispatcher.tick()
    assert execution.started == [second.job_id]
    assert target.clear_count == 0
