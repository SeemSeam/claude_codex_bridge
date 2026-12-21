import json
from threading import Barrier
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from types import SimpleNamespace

import pytest

from ccbd.api_models import DeliveryScope, JobStatus, MessageEnvelope
from ccbd.app_runtime.lifecycle import hot_loop_work_pending
from ccbd.handlers.submit import build_submit_handler
from ccbd.services.dispatcher import DispatchError, JobDispatcher
from ccbd.services.dispatcher_runtime import admission
from ccbd.services.dispatcher_runtime.finalization_runtime import outbox
from ccbd.services.dispatcher_runtime.lifecycle_start_runtime.recovery_runtime import slots
from ccbd.services.dispatcher_runtime.reply_delivery_runtime import preparation_message
from ccbd.services.registry import AgentRegistry
from ccbd.socket_client_runtime.endpoints import _payload_submit
from cli.models import ParsedAskCommand
from cli.services import ask as ask_service
from mailbox_kernel import InboundEventStatus, InboundEventStore, InboundEventType
from message_bureau import AttemptStore, CallbackEdgeState, CallbackEdgeStore, MessageStore, ReplyStore
from message_bureau.reply_payloads import delivery_job_id_from_payload, reply_id_from_payload
from provider_execution.registry import ProviderExecutionRegistry
from provider_execution.service import ExecutionService
from storage.paths import PathLayout
from test_v2_ask_service import _build_context
from test_v2_message_bureau_dispatcher_integration import (
    _bootstrap_test_project, _decision, _empty_provider_reply_decision, _failed_decision, _provider_config, _runtime,
)


def _fixture(tmp_path):
    root = tmp_path / 'repo'
    ctx = _bootstrap_test_project(root)
    layout = PathLayout(root)
    config = _provider_config('codex', 'claude', 'gemini')
    registry = AgentRegistry(layout, config)
    for index, name in enumerate(('codex', 'claude')):
        registry.upsert(_runtime(name, project_id=ctx.project_id, layout=layout, pid=101 + index))
    request = MessageEnvelope(ctx.project_id, 'all', 'user', 'first', 'related', None, 'ask',
                              DeliveryScope.BROADCAST, client_request_id='request-1')
    return JobDispatcher(layout, config, registry), request


def _restart(dispatcher):
    return JobDispatcher(dispatcher._layout, dispatcher._config, dispatcher._registry)


def _single(request):
    return replace(request, to_agent='codex', delivery_scope=DeliveryScope.SINGLE)


def test_concurrent_ack_retries_keep_original_targets_and_receipt(tmp_path):
    dispatcher, request = _fixture(tmp_path)
    with ThreadPoolExecutor(max_workers=5) as executor:
        receipts = list(executor.map(dispatcher.submit, [request] * 10))
    first = receipts[0]
    assert all(receipt == first for receipt in receipts)
    assert {job.agent_name for job in first.jobs} == {'codex', 'claude'}
    dispatcher._registry.upsert(_runtime('gemini', project_id=request.project_id, layout=dispatcher._layout, pid=104))
    dispatcher = _restart(dispatcher)
    assert dispatcher.submit(request) == first
    with pytest.raises(DispatchError, match='different request'):
        dispatcher.submit(replace(request, body='changed'))
    other = dispatcher.submit(replace(request, client_request_id='request-2'))
    assert {job.agent_name for job in other.jobs} == {'codex', 'claude', 'gemini'}
    assert len(MessageStore(dispatcher._layout).list_all()) == 2
    assert [job.job_id for job in dispatcher._job_store.list_agent('codex')] == [
        next(job.job_id for job in receipt.jobs if job.agent_name == 'codex') for receipt in (first, other)
    ]


@pytest.mark.parametrize('stage', ['job', 'event', 'broadcast', 'message', 'attempt', 'inbound', 'flush', 'receipt'])
def test_restart_finishes_only_missing_admission_records(tmp_path, monkeypatch, stage):
    dispatcher, request = _fixture(tmp_path)
    layout = dispatcher._layout
    bureau = dispatcher._message_bureau
    store, method = {
        'job': (dispatcher._job_store, 'append'), 'event': (dispatcher._event_store, 'append'),
        'broadcast': (dispatcher._submission_store, 'append'), 'message': (bureau._message_store, 'append'),
        'attempt': (bureau._attempt_store, 'append'), 'inbound': (bureau._inbound_store, 'append'),
        'flush': (admission, '_flush'), 'receipt': (admission, 'atomic_write_json'),
    }[stage]
    original = getattr(store, method)

    def interrupt(*args, **kwargs):
        original(*args, **kwargs)
        if stage != 'receipt' or 'receipts' in args[0].parts:
            raise SystemExit('lost owner')

    with monkeypatch.context() as patch:
        patch.setattr(store, method, interrupt)
        with pytest.raises(SystemExit, match='lost owner'):
            dispatcher.submit(request)
    assert dispatcher._state.queue_depth('codex') == dispatcher._state.queue_depth('claude') == 0
    restarted = _restart(dispatcher)
    restarted.restore_running_jobs()
    receipt = restarted.submit(request)
    assert {job.agent_name for job in receipt.jobs} == {'codex', 'claude'}
    assert len(restarted._submission_store.list_all()) == 1
    message, = MessageStore(layout).list_all()
    assert message.submission_id == receipt.submission_id
    assert message.reply_policy['expected_reply_count'] == 2
    assert len(AttemptStore(layout).list_message(message.message_id)) == 2
    for row in receipt.jobs:
        job, = restarted._job_store.list_agent(row.agent_name)
        event, = restarted._event_store.read_since(row.agent_name)[1]
        assert event.job_id == job.job_id == row.job_id
        inbound, = InboundEventStore(layout).list_agent(row.agent_name)
        assert inbound.payload_ref == f'job:{row.job_id}'
        assert inbound.message_id == message.message_id
        assert restarted._state.queue_depth(row.agent_name) == 1
    assert {job.job_id for job in restarted.tick()} == {row.job_id for row in receipt.jobs}
    assert restarted.submit(request) == receipt
    assert restarted.tick() == ()


def test_disk_failure_never_publishes_partial_work_or_false_success(tmp_path, monkeypatch):
    dispatcher, request = _fixture(tmp_path)

    def full(*args, **kwargs):
        raise OSError('disk full')

    with monkeypatch.context() as patch:
        patch.setattr(admission, '_flush', full)
        with pytest.raises(OSError, match='disk full'):
            dispatcher.submit(request)
        with pytest.raises(OSError, match='disk full'):
            dispatcher.tick()
        assert not dispatcher._state.active_items()
        assert all(job.status is JobStatus.ACCEPTED for job in dispatcher._job_store.list_agent('codex'))
    assert len(dispatcher.tick()) == 2
    assert len(dispatcher.submit(request).jobs) == 2


def test_callback_admission_stays_bound_to_original_parent(tmp_path, monkeypatch):
    dispatcher, request = _fixture(tmp_path)
    parent = dispatcher.submit(_single(request)).jobs[0]
    dispatcher.tick()
    child = replace(_single(request), client_request_id='child', from_actor='codex', to_agent='claude',
                    route_options={'mode': 'chain'})

    def interrupt(edge):
        raise SystemExit('edge not written')

    monkeypatch.setattr(dispatcher._message_bureau, 'record_callback_edge', interrupt)
    with pytest.raises(SystemExit, match='edge not written'):
        dispatcher.submit(child)
    restarted = _restart(dispatcher)
    restarted.restore_running_jobs()
    receipt = restarted.submit(child)
    edge, = CallbackEdgeStore(dispatcher._layout).list_all()
    assert edge.child_job_id == receipt.jobs[0].job_id
    assert edge.parent_job_id == parent.job_id
    assert len(InboundEventStore(dispatcher._layout).list_agent('claude')) == 1


@pytest.mark.parametrize('body', ['same', 'x' * 8192], ids=['inline', 'artifact'])
def test_cli_reconnect_reuses_wire_identity_but_new_invocation_does_not(tmp_path, monkeypatch, body):
    dispatcher, request = _fixture(tmp_path)
    handle = build_submit_handler(dispatcher)
    context = _build_context(tmp_path / 'repo')
    captured = []

    def submit(envelope):
        payload = _payload_submit(replace(envelope, to_agent='codex', project_id=request.project_id))
        result = handle(payload)
        captured.append(result['job_id'])
        return result

    def reconnect(context, *, request_fn, allow_restart_stale):
        client = SimpleNamespace(submit=submit)
        request_fn(client)  # Response dropped after receipt was committed.
        return request_fn(client)

    monkeypatch.setattr(ask_service, 'invoke_mounted_daemon', reconnect)
    command = ParsedAskCommand(project=None, target='agent1', sender=None, message=body, task_id='related')
    for _ in range(2):
        ask_service.submit_ask(context, command)
    assert captured[0] == captured[1] != captured[2] == captured[3]
    assert len(dispatcher._job_store.list_agent('codex')) == 2


def _interrupt(patch, owner, method, *, before=False, when=lambda *a, **kw: True):
    original = getattr(owner, method)

    def call(*args, **kwargs):
        stop = when(*args, **kwargs)
        if stop and before:
            raise SystemExit('interrupted')
        result = original(*args, **kwargs)
        if stop:
            raise SystemExit('interrupted')
        return result

    patch.setattr(owner, method, call)


def _pending_admission(dispatcher, request, monkeypatch):
    with monkeypatch.context() as patch, pytest.raises(SystemExit, match='interrupted'):
        _interrupt(patch, dispatcher._job_store, 'append', before=True)
        dispatcher.submit(request)
    assert hot_loop_work_pending(SimpleNamespace(dispatcher=dispatcher))


@pytest.mark.parametrize('stage', ['checksum', 'config', 'authority'])
def test_recovery_rejects_invalid_admission(tmp_path, monkeypatch, stage):
    dispatcher, request = _fixture(tmp_path)
    _pending_admission(dispatcher, request, monkeypatch)
    restarted = _restart(dispatcher)
    path = admission._slot(restarted)
    if stage == 'checksum':
        record = json.loads(path.read_text())
        record['record']['jobs'][0]['request']['body'] = 'changed'
        path.write_text(json.dumps(record))
    elif stage == 'config':
        spec = restarted._registry.spec_for('codex')
        monkeypatch.setitem(restarted._config.agents, 'codex', replace(spec, dispatch_disabled=True))
    else:
        def revoked():
            raise DispatchError('authority lost')
        restarted._startup_authority_check = revoked
    with pytest.raises(DispatchError, match='journal|configuration|authority'):
        restarted.tick()
    assert path.exists() and not restarted._state.active_items()
    assert not restarted._job_store.list_agent('codex')


def test_shutdown_catches_prepared_jobs_before_first_append(tmp_path, monkeypatch):
    dispatcher, request = _fixture(tmp_path)
    _pending_admission(dispatcher, request, monkeypatch)
    closed = dispatcher.terminate_nonterminal_jobs(shutdown_reason='stop', forced=True)
    assert {job.agent_name for job in closed} == {'codex', 'claude'}
    assert all(job.status is JobStatus.INCOMPLETE for job in closed)
    assert _restart(dispatcher).tick() == ()


def test_view_failure_after_commit_does_not_change_receipt(tmp_path, monkeypatch):
    dispatcher, request = _fixture(tmp_path)

    def disk_full(*args):
        raise OSError('full')

    monkeypatch.setattr(admission, 'sync_runtime', disk_full)
    original = dispatcher.submit(request)
    assert dispatcher.submit(request) == _restart(dispatcher).submit(request) == original
    assert {job.job_id for job in dispatcher.tick()} == {job.job_id for job in original.jobs}


def _ask(tmp_path):
    dispatcher, request = _fixture(tmp_path)
    job = dispatcher.submit(replace(_single(request), from_actor='claude')).jobs[0]
    dispatcher.tick()
    return dispatcher, job.job_id


@pytest.mark.parametrize('stage', [
    'before_snapshot', 'snapshot', 'job', 'attempt', 'before_reply', 'reply', 'inbound', 'commit',
    'delivery_job', 'delivery_message', 'delivery_attempt', 'delivery_head', 'delivery_scheduled',
])
def test_reply_handoff_survives_each_durable_boundary(tmp_path, monkeypatch, stage):
    dispatcher, job_id = _ask(tmp_path)
    bureau = dispatcher._message_bureau
    delivery = stage.startswith('delivery_')
    if delivery:
        dispatcher.complete(job_id, _decision())
        assert hot_loop_work_pending(SimpleNamespace(dispatcher=dispatcher))
    owner, method = {
        'before_snapshot': (dispatcher._snapshot_writer, 'write_completion'),
        'snapshot': (dispatcher._snapshot_writer, 'write_completion'),
        'job': (dispatcher._job_store, 'append'), 'attempt': (bureau, 'record_attempt_terminal'),
        'before_reply': (bureau, 'record_reply'), 'reply': (bureau._reply_store, 'append'),
        'inbound': (bureau._inbound_store, 'append'), 'commit': (outbox, '_commit'),
        'delivery_job': (dispatcher._job_store, 'append'), 'delivery_message': (bureau._message_store, 'append'),
        'delivery_attempt': (bureau._attempt_store, 'append'),
        'delivery_head': (preparation_message, 'rewrite_reply_head'),
        'delivery_scheduled': (preparation_message, 'record_reply_delivery_scheduled'),
    }[stage]
    with monkeypatch.context() as patch, pytest.raises(SystemExit, match='interrupted'):
        _interrupt(patch, owner, method, before=stage.startswith('before_') or stage == 'commit',
                   when=lambda *a, **kw: stage != 'inbound' or a[0].event_type is InboundEventType.TASK_REPLY)
        if delivery:
            dispatcher.tick()
        else:
            dispatcher.complete(job_id, _decision())
    restarted = _restart(dispatcher)
    restarted.restore_running_jobs()
    assert restarted.get(job_id).status is JobStatus.COMPLETED
    reply, = ReplyStore(restarted._layout).list_all()
    assert reply.reply == 'done'
    started, = restarted.tick()
    assert started.agent_name == 'claude'
    assert not restarted._reply_projection_pending
    inbox = InboundEventStore(restarted._layout)
    events = inbox.list_agent('claude')
    assert len({event.inbound_event_id for event in events}) == 1
    assert events[-1].status is InboundEventStatus.DELIVERING
    assert reply_id_from_payload(events[-1].payload_ref) == reply.reply_id
    assert delivery_job_id_from_payload(events[-1].payload_ref) == started.job_id
    assert len({job.job_id for job in restarted._job_store.list_agent('claude')}) == 1
    scheduled = [e for e in restarted._event_store.read_since('claude')[1] if e.type == 'reply_delivery_scheduled']
    assert [e.job_id for e in scheduled] == [started.job_id]
    with monkeypatch.context() as patch, pytest.raises(SystemExit, match='interrupted'):
        _interrupt(patch, outbox, '_commit', before=True)
        restarted.complete(started.job_id, _decision())
    assert hot_loop_work_pending(SimpleNamespace(dispatcher=restarted))
    recovered = _restart(restarted)
    assert recovered.tick() == ()
    assert not hot_loop_work_pending(SimpleNamespace(dispatcher=recovered))
    assert inbox.list_agent('claude')[-1].status is InboundEventStatus.CONSUMED
    assert ReplyStore(restarted._layout).list_all() == [reply]


@pytest.mark.parametrize('stage', ['partial_attempt', 'committed'])
def test_automatic_retry_recovers_one_broadcast_successor(tmp_path, monkeypatch, stage):
    dispatcher, request = _fixture(tmp_path)
    receipt = dispatcher.submit(request)
    dispatcher.tick()
    source = next(row for row in receipt.jobs if row.agent_name == 'codex')
    with monkeypatch.context() as patch, pytest.raises(SystemExit, match='interrupted'):
        if stage == 'partial_attempt':
            _interrupt(patch, dispatcher._message_bureau._attempt_store, 'append',
                       when=lambda row: row.job_id != source.job_id)
        else:
            _interrupt(patch, outbox, '_commit', before=True)
        dispatcher.complete(source.job_id, _failed_decision())
    restarted = _restart(dispatcher)
    retry, = restarted.tick()
    assert retry.provider_options['retry_source_job_id'] == source.job_id
    assert restarted.tick() == ()
    assert not ReplyStore(restarted._layout).list_all()
    assert restarted._submission_store.get_latest(receipt.submission_id).job_ids == [
        *(row.job_id for row in receipt.jobs), retry.job_id,
    ]
    attempt = AttemptStore(restarted._layout).get_latest_by_job_id(retry.job_id)
    assert attempt.retry_index == 1
    assert InboundEventStore(restarted._layout).get_latest_for_attempt('codex', attempt.attempt_id).status is InboundEventStatus.DELIVERING


def test_derived_notice_does_not_repeat_guidance(tmp_path, monkeypatch):
    dispatcher, source = _ask(tmp_path)
    with monkeypatch.context() as patch, pytest.raises(SystemExit, match='interrupted'):
        _interrupt(patch, dispatcher._message_bureau, 'record_reply', before=True)
        dispatcher.complete(source, _empty_provider_reply_decision())
    notice = dispatcher.get(source).terminal_decision
    restarted = _restart(dispatcher)
    restarted.restore_running_jobs()
    reply, = ReplyStore(restarted._layout).list_all()
    assert reply.reply == notice['reply']
    assert restarted.get(source).terminal_decision == notice


def test_silent_cancel_recovery_keeps_retry_as_only_result(tmp_path, monkeypatch):
    dispatcher, source = _ask(tmp_path)
    with monkeypatch.context() as patch, pytest.raises(SystemExit, match='interrupted'):
        _interrupt(patch, dispatcher._snapshot_writer, 'write_completion', before=True)
        dispatcher.cancel(source, record_reply=False)
    restarted = _restart(dispatcher)
    restarted.restore_running_jobs()
    assert restarted.get(source).status is JobStatus.CANCELLED
    assert not InboundEventStore(restarted._layout).list_agent('claude')
    retry = restarted.retry(source)
    restarted.tick()
    restarted.complete(retry['job_id'], _decision())
    reply, = ReplyStore(restarted._layout).list_all()
    assert reply.reply == 'done'


def _chain(tmp_path):
    dispatcher, request = _fixture(tmp_path)
    parent = dispatcher.submit(_single(request)).jobs[0]
    dispatcher.tick()
    child = dispatcher.submit(replace(_single(request), client_request_id='child', from_actor='codex',
                                      to_agent='claude', route_options={'mode': 'chain'})).jobs[0]
    dispatcher.tick()
    return dispatcher, parent.job_id, child.job_id


def test_child_reply_repair_then_nested_parent_cancel(tmp_path, monkeypatch):
    dispatcher, parent, child = _chain(tmp_path)
    with monkeypatch.context() as patch, pytest.raises(SystemExit, match='interrupted'):
        _interrupt(patch, dispatcher._message_bureau._reply_store, 'append')
        dispatcher.complete(child, _decision())
    restarted = _restart(dispatcher)
    assert restarted.tick() == ()
    edges = CallbackEdgeStore(restarted._layout)
    edge = edges.get_latest_for_child_job(child)
    assert edge.state is CallbackEdgeState.CONTINUATION_SUBMITTED
    successor = edge.continuation_job_id
    assert restarted.get(successor).status is JobStatus.QUEUED
    with monkeypatch.context() as patch, pytest.raises(SystemExit, match='interrupted'):
        _interrupt(patch, restarted._snapshot_writer, 'write_completion', before=True,
                   when=lambda **kw: kw['job_id'] == successor)
        restarted.cancel(parent)
    recovered = _restart(restarted)
    assert recovered.tick() == ()
    assert recovered.get(parent).status is recovered.get(successor).status is JobStatus.CANCELLED
    assert edges.get_latest(edge.edge_id).state is CallbackEdgeState.FAILED
    assert not any(row.event_type is InboundEventType.TASK_REPLY for row in InboundEventStore(restarted._layout).list_agent('codex'))
    assert len(ReplyStore(restarted._layout).list_all()) == 2


def test_delegated_result_not_duplicated_on_recovery(tmp_path, monkeypatch):
    dispatcher, parent, child = _chain(tmp_path)
    with monkeypatch.context() as patch, pytest.raises(SystemExit, match='interrupted'):
        _interrupt(patch, dispatcher._job_store, 'append', when=lambda job: (job.terminal_decision or {}).get('delegated'))
        dispatcher.complete(parent, _decision())
    restarted = _restart(dispatcher)
    restarted.restore_running_jobs()
    assert not ReplyStore(restarted._layout).list_all()
    assert len([e for e in restarted._event_store.read_since('codex')[1] if e.type == 'job_delegated_chain']) == 1
    assert len([j for j in restarted._job_store.list_agent('codex') if (j.terminal_decision or {}).get('delegated')]) == 1
    restarted.complete(child, _decision())
    continuation, = restarted.tick()
    assert continuation.request.message_type == 'chain_continuation'


def test_simultaneous_ticks_claim_only_once(tmp_path):
    dispatcher, request = _fixture(tmp_path)
    row = dispatcher.submit(_single(request)).jobs[0]
    barrier = Barrier(2, timeout=3)
    starts = []

    def draft(*args, **kwargs):
        barrier.wait()
        return True

    dispatcher._execution_service = SimpleNamespace(
        draft_allows_start=draft, start=lambda job, **kwargs: starts.append(job.job_id),
    )
    with ThreadPoolExecutor(max_workers=2) as pool:
        runs = list(pool.map(lambda _: dispatcher.tick(), range(2)))
    assert starts == [row.job_id] == [job.job_id for run in runs for job in run]
    assert len([e for e in InboundEventStore(dispatcher._layout).list_agent('codex')
                if e.status is InboundEventStatus.DELIVERING]) == 1


@pytest.mark.parametrize('reason', ['lease', 'reservation', 'opaque', 'empty_target', 'stop', 'drain'])
def test_blocked_dispatch_keeps_queue_and_does_not_start(tmp_path, monkeypatch, reason):
    base, request = _fixture(tmp_path)
    execution = ExecutionService(ProviderExecutionRegistry(), clock=base._clock)
    monkeypatch.setattr(execution, 'draft_allows_start', lambda *a, **kw: True)
    dispatcher = JobDispatcher(base._layout, base._config, base._registry, execution_service=execution,
                               require_actionable_runtime_binding_for_execution=reason in {'opaque', 'empty_target'})
    if reason == 'empty_target':
        dispatcher._registry.upsert_authority(replace(base._registry.get('codex'), runtime_ref='tmux:'))
    row = dispatcher.submit(_single(request)).jobs[0]
    kernel = dispatcher._message_bureau._mailbox_kernel

    def unreadable(*args):
        raise OSError('unreadable')

    if reason == 'stop':
        dispatcher._dispatch_suspended_fn = unreadable
    elif reason == 'drain':
        monkeypatch.setattr(slots.DrainQueueStore, 'load', unreadable)
    elif reason == 'lease':
        from mailbox_kernel.service_runtime.transitions_runtime.claiming import _delivery_lease
        kernel._lease_store.save(_delivery_lease(kernel, 'codex', 'other', dispatcher._clock()))
    if reason == 'reservation':
        monkeypatch.setattr(execution, 'reserve_start', unreadable)
        with pytest.raises(OSError, match='unreadable'):
            dispatcher.tick()
    else:
        assert dispatcher.tick() == ()
    assert dispatcher.get(row.job_id).status is JobStatus.ACCEPTED
    assert dispatcher._state.queue_depth('codex') == 1 and not execution._starting
    assert kernel.head_pending_event('codex').status is InboundEventStatus.QUEUED
    lease = kernel._lease_store.load('codex')
    assert (lease.inbound_event_id if lease else None) == ('other' if reason == 'lease' else None)


@pytest.mark.parametrize('stage', ['lease', 'attempt', 'job'])
def test_claim_interrupted_before_running_publication(tmp_path, monkeypatch, stage):
    dispatcher, request = _fixture(tmp_path)
    row = dispatcher.submit(_single(request)).jobs[0]
    bureau = dispatcher._message_bureau
    owner, method = {
        'lease': (bureau._mailbox_kernel._lease_store, 'save'),
        'attempt': (bureau, 'mark_attempt_started'),
        'job': (dispatcher._job_store, 'append'),
    }[stage]
    with monkeypatch.context() as patch, pytest.raises(SystemExit, match='interrupted'):
        _interrupt(patch, owner, method, before=True)
        dispatcher.tick()
    restarted = _restart(dispatcher)
    started, = restarted.tick()
    assert started.job_id == row.job_id
    kernel = restarted._message_bureau._mailbox_kernel
    assert kernel._lease_store.load('codex').inbound_event_id == kernel.head_pending_event('codex').inbound_event_id
    assert restarted.tick() == ()


def test_start_reservation_blocks_idle_maintenance(tmp_path):
    dispatcher, _ = _fixture(tmp_path)
    execution = ExecutionService(ProviderExecutionRegistry(), clock=dispatcher._clock)
    app = SimpleNamespace(dispatcher=dispatcher, execution_service=execution)
    token = execution.reserve_start('starting')
    assert hot_loop_work_pending(app)
    execution.release_start('starting', token)
    assert not hot_loop_work_pending(app)
