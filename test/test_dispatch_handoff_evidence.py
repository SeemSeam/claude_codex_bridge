"""Durable dispatch handoff evidence: no automatic replay of an ambiguous handoff."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from threading import Event
from types import SimpleNamespace

import pytest

from ccbd.app_runtime.lifecycle import hot_loop_work_pending
from ccbd.api_models import DeliveryScope, JobStatus, MessageEnvelope, TargetKind
from ccbd.services.dispatcher import DispatchError, JobDispatcher
from ccbd.services.dispatcher_runtime.comms_recover import comms_recover, comms_recoverability_for_job
from ccbd.services.dispatcher_runtime.finalization_retry_runtime.policy import is_retryable_failure
from ccbd.services.dispatcher_runtime.reply_delivery_runtime.repair import repair_agent_reply_delivery_head
from ccbd.services.registry import AgentRegistry
from completion.models import CompletionConfidence, CompletionDecision, CompletionSourceKind, CompletionStatus
from mailbox_kernel import InboundEventStatus
from provider_execution.base import ProviderPollResult, ProviderRuntimeContext, ProviderSubmission
from provider_execution.dispatch_handoff import (
    ACCEPTED,
    INTENT,
    SENT,
    UNSENT,
    UNKNOWN,
    DispatchHandoffEvidence,
    handoff_state_for,
)
from provider_execution.registry import ProviderExecutionRegistry
from provider_execution.service import ExecutionService
from provider_execution.state_models import PersistedExecutionState
from provider_execution.state_store import ExecutionStateStore
from storage.paths import PathLayout

from test_reply_delivery_pending_stall_repair import (
    START,
    _build_dispatcher,
    _decision,
    _delivery_job,
    _submit,
)
from test_v2_ccbd_dispatcher import _bootstrap_test_project, _fake_config, _runtime

NOW = '2026-06-01T00:00:00Z'


def _job(job_id: str = 'job_1', *, provider: str = 'fake') -> SimpleNamespace:
    return SimpleNamespace(job_id=job_id, agent_name='demo', provider=provider)


def _context() -> ProviderRuntimeContext:
    return ProviderRuntimeContext(
        agent_name='demo', workspace_path=str(Path('/tmp/demo').resolve()),
        backend_type='pane-backed', runtime_ref='ref', session_ref='session',
    )


class DeferredSendAdapter:
    """Pane-style adapter that dispatches the prompt from ``poll``, not ``start``."""

    def __init__(self, *, provider: str = 'fake', store=None, start_raises=False, send_on_poll=True) -> None:
        self.provider = provider
        self._store = store
        self._start_raises = start_raises
        self._send_on_poll = send_on_poll
        self.poll_raises = False
        self.sends = 0
        self.evidence_at_start = None

    def start(self, job, *, context, now):
        self.evidence_at_start = None if self._store is None else self._store.load(job.job_id)
        if self._start_raises:
            raise RuntimeError('stopped inside adapter.start')
        return ProviderSubmission(
            job_id=job.job_id, agent_name=job.agent_name, provider=self.provider,
            accepted_at=now, ready_at=now, source_kind=CompletionSourceKind.SESSION_EVENT_LOG, reply='',
            runtime_state={'mode': 'active', 'prompt_sent': False, 'pending_prompt': 'CCB_TASK'},
        )

    def poll(self, submission, *, now):
        if submission.runtime_state.get('prompt_sent'):
            return None
        if not self._send_on_poll:
            return None
        if self.poll_raises:
            raise RuntimeError('stopped inside the sending poll')
        self.sends += 1
        return ProviderPollResult(
            submission=replace(submission, runtime_state={**submission.runtime_state, 'prompt_sent': True}),
        )

    def export_runtime_state(self, submission):
        return dict(submission.runtime_state)

    def resume(self, job, submission, *, context, persisted_state, now):
        return submission


def _service(adapter, store) -> ExecutionService:
    return ExecutionService(ProviderExecutionRegistry([adapter]), clock=lambda: NOW, state_store=store)


def _store(tmp_path: Path) -> ExecutionStateStore:
    return ExecutionStateStore(PathLayout(tmp_path))


def _persisted(
    job_id: str, *, provider: str, evidence=None, runtime_state=None, decision=None, agent_name='demo',
) -> PersistedExecutionState:
    return PersistedExecutionState(
        submission=ProviderSubmission(
            job_id=job_id, agent_name=agent_name, provider=provider, accepted_at=START, ready_at=START,
            source_kind=CompletionSourceKind.SESSION_EVENT_LOG, reply='', runtime_state=dict(runtime_state or {}),
        ),
        runtime_context=None,
        resume_capable=True,
        persisted_at=START,
        pending_decision=decision,
        dispatch_handoff=evidence,
    )

@pytest.mark.parametrize(('runtime_state', 'expected'), [
    ({'prompt_sent': False, 'anchor_seen': True}, UNSENT),
    ({'prompt_sent': False, 'draft_guard_pending': True}, UNSENT),
    ({'prompt_sent': True}, SENT),
    ({'prompt_sent': True, 'task_admission': 'unknown_no_replay'}, SENT),
    ({'prompt_sent': True, 'delivery_state': 'accepted'}, ACCEPTED),
    ({'prompt_sent': True, 'anchor_seen': True}, ACCEPTED),
    ({'prompt_sent': True, 'draft_guard_send_unknown': True}, UNKNOWN),
    ({'mode': 'error', 'reason': 'runtime_unavailable'}, UNSENT),
    ({'mode': 'active'}, SENT),
    ({}, SENT),
])
def test_handoff_state_follows_adapter_dispatch_markers(runtime_state, expected) -> None:
    assert handoff_state_for(runtime_state) == expected


def test_start_arms_durable_intent_before_the_adapter_call(tmp_path: Path) -> None:
    store = _store(tmp_path)
    adapter = DeferredSendAdapter(store=store)

    service = _service(adapter, store)
    service.start(_job(), runtime_context=_context())

    assert adapter.evidence_at_start is not None
    assert adapter.evidence_at_start.dispatch_handoff.state == INTENT
    assert store.load('job_1').dispatch_handoff.state == UNSENT
    assert store.load('job_1').resume_capable is True


def test_stop_inside_adapter_start_is_ambiguous_and_never_restored(tmp_path: Path) -> None:
    store = _store(tmp_path)
    with pytest.raises(RuntimeError):
        _service(DeferredSendAdapter(store=store, start_raises=True), store).start(_job(), runtime_context=_context())
    assert store.load('job_1').dispatch_handoff.state == INTENT

    restarted_adapter = DeferredSendAdapter()
    restarted = _service(restarted_adapter, store)

    restored = restarted.restore(_job(), runtime_context=_context())

    assert restored.status == 'handoff_unknown'
    assert restored.reason == 'dispatch_handoff_unknown'
    assert restored.restored is False
    assert store.load('job_1') is None
    assert restarted.poll() == ()
    assert restarted_adapter.sends == 0


def test_stop_inside_sending_poll_leaves_intent_that_blocks_restore(tmp_path: Path) -> None:
    store = _store(tmp_path)
    adapter = DeferredSendAdapter(store=store)
    service = _service(adapter, store)
    service.start(_job(), runtime_context=_context())
    adapter.poll_raises = True

    with pytest.raises(RuntimeError):
        service.poll()

    assert store.load('job_1').dispatch_handoff.state == INTENT
    restarted_adapter = DeferredSendAdapter()
    restarted = _service(restarted_adapter, store)
    assert restarted.restore(_job(), runtime_context=_context()).restored is False
    assert restarted.poll() == ()
    assert restarted_adapter.sends == 0


def test_poll_without_dispatch_settles_intent_so_the_original_send_still_happens(tmp_path: Path) -> None:
    store = _store(tmp_path)
    service = _service(DeferredSendAdapter(store=store, send_on_poll=False), store)
    service.start(_job(), runtime_context=_context())

    assert service.poll() == ()
    assert store.load('job_1').dispatch_handoff.state == UNSENT

    restarted_adapter = DeferredSendAdapter()
    restarted = _service(restarted_adapter, store)
    assert restarted.restore(_job(), runtime_context=_context()).restored is True
    restarted.poll()
    assert restarted_adapter.sends == 1


def test_dispatched_prompt_restores_without_a_second_send(tmp_path: Path) -> None:
    store = _store(tmp_path)
    adapter = DeferredSendAdapter(store=store)
    service = _service(adapter, store)
    service.start(_job(), runtime_context=_context())
    service.poll()
    assert adapter.sends == 1
    assert store.load('job_1').dispatch_handoff.state == SENT

    restarted_adapter = DeferredSendAdapter()
    restarted = _service(restarted_adapter, store)
    assert restarted.restore(_job(), runtime_context=_context()).restored is True
    restarted.poll()
    assert restarted_adapter.sends == 0
    assert store.load('job_1').dispatch_handoff.state == SENT


def test_known_terminal_outcome_is_restored_despite_ambiguous_evidence(tmp_path: Path) -> None:
    decision = CompletionDecision(
        terminal=True, status=CompletionStatus.FAILED, reason='draft_guard_send_unknown',
        confidence=CompletionConfidence.DEGRADED, reply='', anchor_seen=False,
        reply_started=False, reply_stable=False, provider_turn_ref=None, source_cursor=None,
        finished_at=NOW, diagnostics={},
    )
    store = _store(tmp_path)
    store.save(_persisted(
        'job_1', provider='fake', decision=decision,
        evidence=DispatchHandoffEvidence(UNKNOWN, START, 'derived'),
        runtime_state={'mode': 'active', 'prompt_sent': True, 'draft_guard_send_unknown': True},
    ))

    restored = _service(DeferredSendAdapter(), store).restore(_job(), runtime_context=_context())

    assert restored.status == 'terminal_pending'
    assert restored.decision == decision


@pytest.mark.parametrize(('runtime_state', 'expected'), [
    ({'mode': 'active', 'prompt_sent': False}, UNSENT),
    ({'mode': 'active', 'prompt_sent': True}, SENT),
])
def test_legacy_record_without_evidence_is_classified_from_markers(tmp_path, runtime_state, expected) -> None:
    store = _store(tmp_path)
    store.save(_persisted('job_1', provider='fake', runtime_state=runtime_state))
    adapter = DeferredSendAdapter()
    restarted = _service(adapter, store)

    assert restarted.restore(_job(), runtime_context=_context()).restored is True
    assert store.load('job_1').dispatch_handoff.state == expected
    restarted.poll()
    assert adapter.sends == (1 if expected == UNSENT else 0)


def _terminal(status: CompletionStatus, reason: str, **diagnostics) -> CompletionDecision:
    return CompletionDecision(
        terminal=True, status=status, reason=reason, confidence=CompletionConfidence.DEGRADED,
        reply='', anchor_seen=False, reply_started=False, reply_stable=False,
        provider_turn_ref=None, source_cursor=None, finished_at=NOW, diagnostics=dict(diagnostics),
    )


@pytest.mark.parametrize('status', [CompletionStatus.FAILED, CompletionStatus.INCOMPLETE])
def test_ambiguous_handoff_is_never_retryable_whatever_the_policy_says(status) -> None:
    policy = {
        'mode': 'auto', 'max_attempts': 3,
        'retryable_reasons': ['runtime_unavailable', 'draft_guard_send_unknown'],
        'retry_runtime_when_resume_supported': True,
        'retryable_runtime_reasons': ['runtime_unavailable'],
    }
    proven_unsent = _terminal(status, 'runtime_unavailable', delivery_retryable=True)
    ambiguous = _terminal(status, 'runtime_unavailable', delivery_retryable=True, dispatch_handoff=UNKNOWN)

    assert is_retryable_failure(proven_unsent, retry_policy=policy, provider_supports_resume_value=True)
    assert not is_retryable_failure(ambiguous, retry_policy=policy, provider_supports_resume_value=True)


def _submit_ask(dispatcher, ctx, *, body: str) -> str:
    receipt = dispatcher.submit(MessageEnvelope(
        project_id=ctx.project_id, to_agent='demo', from_actor='user', body=body, task_id=None,
        reply_to=None, message_type='ask', delivery_scope=DeliveryScope.SINGLE,
    ))
    return receipt.jobs[0].job_id


def _event_types(dispatcher, job_id: str) -> list[str]:
    return [event['type'] for event in dispatcher.watch(job_id, start_line=0)['events']]


@pytest.mark.parametrize('interrupt_restore', [False, True])
def test_restart_ends_an_ambiguous_request_handoff_visibly_without_retry(tmp_path, monkeypatch, interrupt_restore) -> None:
    project_root = tmp_path / 'repo-ambiguous-request'
    ctx = _bootstrap_test_project(project_root)
    layout = PathLayout(project_root)
    config = _fake_config()
    registry = AgentRegistry(layout, config)
    registry.upsert(_runtime('demo', project_id=ctx.project_id, layout=layout, pid=101))
    store = _store(tmp_path)
    adapter = DeferredSendAdapter(store=store)
    dispatcher = JobDispatcher(
        layout, config, registry, execution_service=_service(adapter, store), clock=lambda: NOW,
    )
    job_id = _submit_ask(dispatcher, ctx, body='ambiguous handoff')
    dispatcher.tick()
    adapter.poll_raises = True
    with pytest.raises(RuntimeError):
        dispatcher.poll_completions()
    assert store.load(job_id).dispatch_handoff.state == INTENT
    audit = comms_recover(dispatcher, {'job_id': job_id, 'block_reason': 'job_running_stale'})
    assert audit['noop_reason'] == 'dispatch_handoff_unknown'
    assert dispatcher.get(job_id).status is JobStatus.RUNNING

    if interrupt_restore:
        interrupted = JobDispatcher(
            layout, config, registry, clock=lambda: NOW,
            execution_service=ExecutionService(ProviderExecutionRegistry(), clock=lambda: NOW, state_store=store),
        )
        monkeypatch.setattr(interrupted, 'complete', _stop_before_terminal)
        with pytest.raises(SystemExit, match='before terminal'):
            interrupted.restore_running_jobs()
        assert interrupted.get(job_id).status is JobStatus.RUNNING
        assert store.load(job_id).dispatch_handoff.state == INTENT

    restarted_adapter = DeferredSendAdapter()
    restarted = JobDispatcher(
        layout, config, registry, execution_service=_service(restarted_adapter, store), clock=lambda: NOW,
    )

    completed = restarted.restore_running_jobs()

    assert store.load(job_id) is None
    assert len(completed) == 1
    terminal = restarted.get(job_id)
    assert terminal.status is JobStatus.INCOMPLETE
    decision = terminal.terminal_decision
    assert decision['reason'] == 'ccbd_restart_dispatch_handoff_unknown'
    assert decision['diagnostics']['dispatch_handoff'] == UNKNOWN
    assert decision['diagnostics']['automatic_retry'] is False
    assert decision['diagnostics']['delivery_retryable'] is False
    assert 'cannot prove whether the prompt reached' in decision['reply']
    assert restarted.last_restore_report(project_id=ctx.project_id).entries[0].status == 'handoff_unknown'
    assert restarted.poll_completions() == ()
    assert restarted_adapter.sends == 0
    assert 'job_retry_scheduled' not in _event_types(restarted, job_id)
    assert not comms_recoverability_for_job(restarted, terminal).recoverable
    with pytest.raises(DispatchError, match='dispatch_handoff_unknown'):
        restarted.retry(job_id)
    audit = comms_recover(restarted, job_id)
    assert audit['status'] == 'noop'
    assert audit['noop_reason'] == 'dispatch_handoff_unknown'


def test_cancel_between_running_publication_and_adapter_entry(tmp_path, monkeypatch):
    ctx = _bootstrap_test_project(tmp_path / 'repo')
    layout = PathLayout(tmp_path / 'repo')
    config = _fake_config()
    registry = AgentRegistry(layout, config)
    registry.upsert(_runtime('demo', project_id=ctx.project_id, layout=layout, pid=101))
    store = _store(tmp_path)
    adapter = DeferredSendAdapter(store=store)
    execution = _service(adapter, store)
    dispatcher = JobDispatcher(layout, config, registry, execution_service=execution, clock=lambda: NOW)
    job_id = _submit_ask(dispatcher, ctx, body='cancel before start')
    start = execution.start

    def cancel_first(job, **kwargs):
        dispatcher.cancel(job.job_id)
        return start(job, **kwargs)

    monkeypatch.setattr(execution, 'start', cancel_first)
    assert dispatcher.tick() == ()
    assert dispatcher.get(job_id).status is JobStatus.CANCELLED
    assert adapter.evidence_at_start is None and store.load(job_id) is None
    assert not execution._active and not execution._starting


def test_provider_start_failure_without_recorded_outcome_is_marked_unknown(tmp_path: Path) -> None:
    project_root = tmp_path / 'repo-unknown-start'
    ctx = _bootstrap_test_project(project_root)
    layout = PathLayout(project_root)
    config = _fake_config()
    registry = AgentRegistry(layout, config)
    registry.upsert(_runtime('demo', project_id=ctx.project_id, layout=layout, pid=101))
    store = _store(tmp_path)
    dispatcher = JobDispatcher(
        layout, config, registry,
        execution_service=_service(DeferredSendAdapter(store=store, start_raises=True), store),
        clock=lambda: NOW,
    )
    job_id = _submit_ask(dispatcher, ctx, body='start outcome unknown')

    dispatcher.tick()

    terminal = dispatcher.get(job_id)
    assert terminal.status is JobStatus.FAILED
    decision = terminal.terminal_decision
    assert decision['reason'] == 'provider_start_failed'
    assert decision['diagnostics']['dispatch_handoff'] == UNKNOWN
    assert decision['diagnostics']['automatic_retry'] is False
    assert 'cannot prove whether the prompt reached' in decision['reply']
    assert 'job_retry_scheduled' not in _event_types(dispatcher, job_id)


class ObservingAdapter:
    """Observer of a restored delivery turn; ``resume`` never re-dispatches."""

    def __init__(self, provider: str) -> None:
        self.provider = provider

    def start(self, job, *, context, now):
        return ProviderSubmission(
            job_id=job.job_id, agent_name=job.agent_name, provider=self.provider,
            accepted_at=now, ready_at=now, source_kind=CompletionSourceKind.SESSION_EVENT_LOG, reply='',
            runtime_state={'mode': 'active', 'prompt_sent': False},
        )

    def poll(self, submission, *, now):
        return None

    def export_runtime_state(self, submission):
        return dict(submission.runtime_state)

    def resume(self, job, submission, *, context, persisted_state, now):
        return submission


def _running_delivery_job(tmp_path: Path, name: str):
    ctx, layout, config, registry, dispatcher, clock = _build_dispatcher(tmp_path / name)
    source = _submit(dispatcher, ctx, sender='agent2', target='agent1')
    dispatcher.tick()
    dispatcher.complete(source, _decision(CompletionStatus.COMPLETED, reply='OK'))
    dispatcher.tick()
    delivery = dispatcher.get(_delivery_job(dispatcher, 'agent2').job_id)
    return ctx, layout, config, registry, dispatcher, delivery


def _restart_with_record(tmp_path, layout, config, registry, record: PersistedExecutionState):
    store = _store(tmp_path)
    store.save(record)
    restarted = JobDispatcher(
        layout, config, registry, clock=lambda: START,
        execution_service=ExecutionService(
            ProviderExecutionRegistry([ObservingAdapter(record.provider)]), clock=lambda: START, state_store=store,
        ),
    )
    return restarted, store


def _head_status(dispatcher, agent_name: str):
    head = dispatcher._message_bureau_control._mailbox_kernel.head_pending_event(agent_name)
    return None if head is None else head.status


def test_restart_never_requeues_a_reply_whose_handoff_is_ambiguous(tmp_path: Path) -> None:
    _, layout, config, registry, _, delivery = _running_delivery_job(tmp_path, 'repo-reply-unknown')
    assert delivery.status is JobStatus.RUNNING
    restarted, _ = _restart_with_record(tmp_path, layout, config, registry, _persisted(
        delivery.job_id, provider='claude', agent_name=delivery.agent_name, evidence=DispatchHandoffEvidence(INTENT, START, 'adapter_poll'),
        runtime_state={'mode': 'active', 'prompt_sent': False},
    ))

    completed = restarted.restore_running_jobs()

    assert [job.job_id for job in completed] == [delivery.job_id]
    terminal = restarted.get(delivery.job_id)
    assert terminal.status is JobStatus.INCOMPLETE
    assert terminal.terminal_decision['reason'] == 'reply_delivery_handoff_unknown'
    assert terminal.terminal_decision['diagnostics']['dispatch_handoff'] == UNKNOWN
    assert terminal.terminal_decision['diagnostics']['automatic_retry'] is False
    events = restarted._event_store.read_since_target(TargetKind.AGENT, 'agent2', 0)[1]
    types = [record.type for record in events if record.job_id == delivery.job_id]
    assert 'reply_delivery_abandoned' in types
    assert 'reply_delivery_requeued' not in types
    abandoned = next(record for record in events if record.type == 'reply_delivery_abandoned')
    assert abandoned.payload['dispatch_handoff'] == UNKNOWN
    assert restarted.last_restore_report(project_id='p').entries[0].status == 'handoff_unknown'
    restarted.tick()
    assert {job.job_id for job in restarted._job_store.list_agent('agent2')
            if job.request.message_type == 'reply_delivery'} == {delivery.job_id}


def test_restart_keeps_observing_a_reply_that_already_left(tmp_path: Path) -> None:
    _, layout, config, registry, _, delivery = _running_delivery_job(tmp_path, 'repo-reply-sent')
    restarted, store = _restart_with_record(tmp_path, layout, config, registry, _persisted(
        delivery.job_id, provider='claude', agent_name=delivery.agent_name, evidence=DispatchHandoffEvidence(SENT, START, 'derived'),
        runtime_state={'mode': 'active', 'prompt_sent': True},
    ))

    completed = restarted.restore_running_jobs()

    assert [job.status for job in completed] == [JobStatus.RUNNING]
    assert restarted.get(delivery.job_id).status is JobStatus.RUNNING
    assert store.load(delivery.job_id).dispatch_handoff.state == SENT
    assert _head_status(restarted, 'agent2') is InboundEventStatus.DELIVERING
    types = [record.type for record in restarted._event_store.read_since_target(TargetKind.AGENT, 'agent2', 0)[1]
             if record.job_id == delivery.job_id]
    assert 'reply_delivery_requeued' not in types
    assert restarted.poll_completions() == ()
    restarted.complete(delivery.job_id, _decision(CompletionStatus.COMPLETED))
    assert _head_status(restarted, 'agent2') is None


def test_restart_still_requeues_a_reply_proven_unsent(tmp_path: Path) -> None:
    _, layout, config, registry, _, delivery = _running_delivery_job(tmp_path, 'repo-reply-unsent')
    restarted, _ = _restart_with_record(tmp_path, layout, config, registry, _persisted(
        delivery.job_id, provider='claude', agent_name=delivery.agent_name, runtime_state={'mode': 'active', 'prompt_sent': False},
    ))

    completed = restarted.restore_running_jobs()

    assert [job.status for job in completed] == [JobStatus.INCOMPLETE]
    assert completed[0].terminal_decision['reason'] == 'reply_delivery_restart_requeued'
    types = [record.type for record in restarted._event_store.read_since_target(TargetKind.AGENT, 'agent2', 0)[1]
             if record.job_id == delivery.job_id]
    assert 'reply_delivery_requeued' in types
    assert _head_status(restarted, 'agent2') is InboundEventStatus.QUEUED
    restarted.tick()
    delivery_ids = {job.job_id for job in restarted._job_store.list_agent('agent2')
                    if job.request.message_type == 'reply_delivery'}
    assert delivery.job_id in delivery_ids
    assert len(delivery_ids) == 2
    assert restarted.last_restore_report(project_id='p').entries[0].status == 'abandoned'


def test_unobservable_dispatched_reply_ends_without_requeue(tmp_path: Path) -> None:
    _, layout, config, registry, _, delivery = _running_delivery_job(tmp_path, 'repo-reply-unobservable')
    record = replace(_persisted(
        delivery.job_id, provider='claude', agent_name=delivery.agent_name, evidence=DispatchHandoffEvidence(ACCEPTED, START, 'derived'),
        runtime_state={'mode': 'active', 'prompt_sent': True},
    ), resume_capable=False)
    restarted, _ = _restart_with_record(tmp_path, layout, config, registry, record)

    completed = restarted.restore_running_jobs()

    assert [job.status for job in completed] == [JobStatus.INCOMPLETE]
    assert completed[0].terminal_decision['reason'] == 'reply_delivery_receipt_unknown'
    assert completed[0].terminal_decision['diagnostics']['dispatch_handoff'] == ACCEPTED
    types = [record.type for record in restarted._event_store.read_since_target(TargetKind.AGENT, 'agent2', 0)[1]
             if record.job_id == delivery.job_id]
    assert 'reply_delivery_requeued' not in types
    assert 'reply_delivery_terminal_after_delivery' in types
    assert _head_status(restarted, 'agent2') is None


@pytest.mark.parametrize(('evidence_state', 'requeues'), [
    (SENT, False), (ACCEPTED, False), (INTENT, False), (UNKNOWN, False), (UNSENT, True),
])
def test_stale_running_repair_replays_only_a_proven_unsent_reply(tmp_path, evidence_state, requeues) -> None:
    _, layout, config, registry, dispatcher, delivery = _running_delivery_job(tmp_path, f'repo-repair-{evidence_state}')
    store = _store(tmp_path)
    store.save(_persisted(
        delivery.job_id, provider='claude', agent_name=delivery.agent_name, evidence=DispatchHandoffEvidence(evidence_state, START),
        runtime_state={'mode': 'active', 'prompt_sent': evidence_state != UNSENT},
    ))
    dispatcher._execution_service = SimpleNamespace(_state_store=store, finish=lambda _job_id: None)

    repair_agent_reply_delivery_head(dispatcher, 'agent2')

    types = [record.type for record in dispatcher._event_store.read_since_target(TargetKind.AGENT, 'agent2', 0)[1]
             if record.job_id == delivery.job_id]
    assert ('reply_delivery_requeued' in types) is requeues
    terminal = dispatcher.get(delivery.job_id)
    diagnostics = terminal.terminal_decision['diagnostics']
    assert diagnostics.get('dispatch_handoff') == {UNSENT: None, INTENT: UNKNOWN}.get(evidence_state, evidence_state)
    if evidence_state in {INTENT, UNKNOWN}:
        assert diagnostics['automatic_retry'] is diagnostics['delivery_retryable'] is False
        assert diagnostics['dispatch_handoff_evidence'] == evidence_state
    expected = InboundEventStatus.QUEUED if requeues else None
    assert _head_status(dispatcher, 'agent2') is expected


def _stop_before_terminal(*args, **kwargs):
    raise SystemExit('before terminal')


@pytest.mark.parametrize('failure', ['after_send', 'persist'])
def test_next_poll_terminalizes_instead_of_resending(tmp_path, monkeypatch, failure):
    root = tmp_path / 'repo-send-error'
    ctx = _bootstrap_test_project(root)
    layout = PathLayout(root)
    config = _fake_config()
    registry = AgentRegistry(layout, config)
    registry.upsert(_runtime('demo', project_id=ctx.project_id, layout=layout, pid=101))
    store = _store(tmp_path)
    adapter = DeferredSendAdapter()
    service = _service(adapter, store)
    dispatcher = JobDispatcher(layout, config, registry, execution_service=service, clock=lambda: NOW)
    job_id = _submit_ask(dispatcher, ctx, body='poll failure')
    dispatcher.tick()
    poll, save = adapter.poll, store.save

    def send_then_fail(*args, **kwargs):
        poll(*args, **kwargs)
        raise OSError('interrupted')

    def fail_receipt(record):
        if record.dispatch_handoff.state == SENT:
            raise OSError('interrupted')
        save(record)

    with monkeypatch.context() as patch, pytest.raises(OSError, match='interrupted'):
        if failure == 'after_send':
            patch.setattr(adapter, 'poll', send_then_fail)
        else:
            patch.setattr(store, 'save', fail_receipt)
        dispatcher.poll_completions()
    assert store.load(job_id).dispatch_handoff.state == INTENT
    assert hot_loop_work_pending(SimpleNamespace(execution_service=service))
    terminal, = dispatcher.poll_completions()
    assert terminal.status is JobStatus.INCOMPLETE
    assert terminal.terminal_decision['diagnostics']['dispatch_handoff'] == UNKNOWN
    assert terminal.terminal_decision['diagnostics']['dispatch_handoff_reason'] == 'adapter_poll'
    assert not terminal.terminal_decision['diagnostics']['automatic_retry']
    assert 'cannot prove' in terminal.terminal_decision['reply']
    assert dispatcher.poll_completions() == ()
    assert adapter.sends == 1
    assert not hot_loop_work_pending(SimpleNamespace(execution_service=service))
    with pytest.raises(DispatchError, match='dispatch_handoff_unknown'):
        dispatcher.retry(job_id)


@pytest.mark.parametrize('cancel', [False, True])
def test_poll_is_single_flight_and_does_not_hold_cancel_lock(tmp_path, monkeypatch, cancel):
    store = _store(tmp_path)
    adapter = DeferredSendAdapter()
    service = _service(adapter, store)
    service.start(_job(), runtime_context=_context())
    entered, release = Event(), Event()
    poll = adapter.poll

    def blocking(submission, *, now):
        assert not entered.is_set(), 'duplicate poll'
        entered.set()
        assert release.wait(5)
        return None if cancel else poll(submission, now=now)

    monkeypatch.setattr(adapter, 'poll', blocking)
    with ThreadPoolExecutor(max_workers=2) as executor:
        first = executor.submit(service.poll)
        try:
            assert entered.wait(5)
            assert executor.submit(service.poll).result(timeout=2) == ()
            if cancel:
                executor.submit(service.cancel, 'job_1').result(timeout=2)
                assert hot_loop_work_pending(SimpleNamespace(execution_service=service))
        finally:
            release.set()
        assert first.result(timeout=5) == ()
    if cancel:
        assert store.load('job_1') is None
        assert not hot_loop_work_pending(SimpleNamespace(execution_service=service))
    else:
        assert adapter.sends == 1
        assert store.load('job_1').dispatch_handoff.state == SENT


@pytest.mark.parametrize('state', [SENT, ACCEPTED, INTENT])
def test_second_restart_preserves_reply_evidence_until_terminal(tmp_path, monkeypatch, state):
    _, layout, config, registry, _, delivery = _running_delivery_job(tmp_path, 'repo-restart-twice')
    record = replace(_persisted(
        delivery.job_id, provider=delivery.provider, agent_name=delivery.agent_name,
        evidence=DispatchHandoffEvidence(state, START, 'adapter_poll'),
        runtime_state={'mode': 'active', 'prompt_sent': state != INTENT},
    ), resume_capable=False)
    first, store = _restart_with_record(tmp_path, layout, config, registry, record)
    monkeypatch.setattr(first, 'complete', _stop_before_terminal)
    with pytest.raises(SystemExit, match='before terminal'):
        first.restore_running_jobs()
    assert first.get(delivery.job_id).status is JobStatus.RUNNING
    assert store.load(delivery.job_id).dispatch_handoff == record.dispatch_handoff
    adapter = DeferredSendAdapter(provider=delivery.provider)
    second = JobDispatcher(layout, config, registry, execution_service=_service(adapter, store), clock=lambda: START)
    terminal, = second.restore_running_jobs()
    assert terminal.terminal_decision['diagnostics']['dispatch_handoff'] == (UNKNOWN if state == INTENT else state)
    assert store.load(delivery.job_id) is None
    assert _head_status(second, 'agent2') is None
    assert second.tick() == ()
    assert second.poll_completions() == ()
    assert adapter.sends == 0
    events = second._event_store.read_since_target(TargetKind.AGENT, 'agent2', 0)[1]
    types = [event.type for event in events if event.job_id == delivery.job_id]
    assert 'reply_delivery_requeued' not in types
    assert types.count('reply_delivery_abandoned' if state == INTENT else 'reply_delivery_terminal_after_delivery') == 1


def test_failed_read_cannot_requeue_running_reply(tmp_path, monkeypatch):
    _, _, _, _, dispatcher, delivery = _running_delivery_job(tmp_path, 'repo-read-failure')
    store = _store(tmp_path)
    dispatcher._execution_service = _service(DeferredSendAdapter(provider=delivery.provider), store)

    def unreadable(job_id):
        raise OSError('cannot read')

    monkeypatch.setattr(store, 'load', unreadable)
    assert repair_agent_reply_delivery_head(dispatcher, 'agent2') is None
    assert dispatcher.get(delivery.job_id).status is JobStatus.RUNNING
    assert _head_status(dispatcher, 'agent2') is InboundEventStatus.DELIVERING


@pytest.mark.parametrize(('state', 'reason'), [(UNKNOWN, 'draft_guard_send_unknown'), (SENT, 'transport_error')])
def test_pending_reply_failure_cannot_lose_evidence_when_adapter_is_missing(tmp_path, state, reason):
    _, layout, config, registry, _, delivery = _running_delivery_job(tmp_path, 'repo-terminal-pending')
    store = _store(tmp_path)
    store.save(_persisted(
        delivery.job_id, provider=delivery.provider, agent_name=delivery.agent_name,
        evidence=DispatchHandoffEvidence(state, START), decision=_terminal(CompletionStatus.FAILED, reason),
    ))
    execution = ExecutionService(ProviderExecutionRegistry(), clock=lambda: START, state_store=store)
    restarted = JobDispatcher(layout, config, registry, execution_service=execution, clock=lambda: START)
    terminal, = restarted.restore_running_jobs()
    assert terminal.terminal_decision['reason'] == reason
    diagnostics = terminal.terminal_decision['diagnostics']
    assert diagnostics['dispatch_handoff'] == state
    assert diagnostics['automatic_retry'] is diagnostics['delivery_retryable'] is False
    assert _head_status(restarted, 'agent2') is None
    assert restarted.tick() == ()


def test_restore_refuses_regressed_dispatch_markers(tmp_path):
    store = _store(tmp_path)
    store.save(_persisted('job_1', provider='fake', evidence=DispatchHandoffEvidence(SENT, NOW),
                          runtime_state={'prompt_sent': False}))
    adapter = DeferredSendAdapter()
    service = _service(adapter, store)
    assert service.restore(_job()).reason == 'dispatch_state_regressed'
    assert service.poll() == ()
    assert adapter.sends == 0


def test_invalid_handoff_is_not_legacy_unsent(tmp_path):
    record = _persisted('job_1', provider='fake', runtime_state={'prompt_sent': False}).to_record()
    record['dispatch_handoff'] = {'state': 'broken'}
    store = _store(tmp_path)
    store.save(PersistedExecutionState.from_record(record))
    assert _service(DeferredSendAdapter(), store).restore(_job()).status == 'handoff_unknown'
