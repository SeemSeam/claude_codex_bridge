"""Execution channel to a non-OMP residency worker: the real supervisor protocol over a real socket.

The supervisor is the production one and speaks over its control socket; only the native
Provider child is a scripted double that records every task it is given.
"""
from __future__ import annotations

from dataclasses import replace
import hashlib
import json
import os
import secrets
import socket
import subprocess
import sys
import threading
from types import SimpleNamespace as NS

import pytest

from ccbd.services.dispatcher import JobDispatcher
from ccbd.services.registry import AgentRegistry
from completion.models import CompletionStatus
from provider_backends.residency import execution, supervisor as s, transport
from provider_execution import residency_route
from provider_execution.base import ProviderSubmission
from provider_execution.dispatch_handoff import ACCEPTED, SENT, UNSENT, handoff_state_for
from provider_execution.registry import ProviderExecutionRegistry
from provider_execution.service import ExecutionService
from provider_execution.state_store import ExecutionStateStore
from storage.paths import PathLayout
from test_ccbd_residency import _bootstrap, _config, _runtime, _wait_until

SIGNATURE = 'b' * 64
NOW = '2026-12-16T00:00:00Z'
COMMON = dict(signature=SIGNATURE, actor='alpha', launch='launch-1', generation=3, project_id='proj')


class Driver:
    """A scripted native session with one real child process; it records every task."""

    def __init__(self, history):
        self.proc = self.session = None
        self.revision, self.running, self.cancelled, self.durable = '', False, False, False
        self.history = history
        self.gate = threading.Event()
        self.gate.set()
        self.runs = []
        self.failure, self.recordable = '', True  # a native error to raise; whether a finished turn can be recorded

    def open(self, checkpoint=None):
        self.session = 'sess-' + secrets.token_hex(8) if checkpoint is None else checkpoint['session_id']
        self.proc = subprocess.Popen([sys.executable, '-c', 'import sys; sys.stdin.read()'],
                                     stdin=subprocess.PIPE, start_new_session=True)

    def probe(self):
        return dict(session_id=self.session, revision=self.revision, idle=not self.running,
                    reason='task_running' if self.running else 'idle', pid=self.proc.pid)

    def checkpoint(self):
        if not self.durable or not self.recordable:
            raise ValueError('history not durable')  # no turn has been said in this session yet
        return {'fake_path': str(self.history)}

    def run(self, body, *, delivery_id, reply):
        self.running = True
        try:
            self.gate.wait(10)
            if self.cancelled:
                raise RuntimeError('fake_cancelled')
            if self.failure:
                raise RuntimeError(self.failure)
            self.revision = hashlib.sha256(body.encode()).hexdigest()
            self.runs.append((body, delivery_id, reply))
            # The finished turn is native history: the supervisor records it before it reports success.
            self.history.write_text(json.dumps(dict(session_id=self.session, revision=self.revision)))
            self.durable = True
            return 'echo:' + body
        finally:
            self.running = False

    def cancel(self):
        self.cancelled = True
        self.gate.set()

    def close(self):
        if self.running:
            raise RuntimeError('fake busy')
        if self.proc is not None:
            self.proc.stdin.close()
            self.proc.wait(5)
            self.proc = None

    def destroy(self):
        if self.proc is not None:
            self.proc.kill()
            self.proc.wait(5)
            self.proc = None


class Inner:
    """The ordinary pane adapter. A worker's job must never reach it."""

    provider = 'claude'

    def __init__(self):
        self.calls = []

    def start(self, job, *, context, now):
        self.calls.append('start')
        return ProviderSubmission(job_id=job.job_id, agent_name=job.agent_name, provider='claude', accepted_at=now,
                                  ready_at=now, source_kind='session_event_log', reply='', runtime_state={'mode': 'active'})

    def poll(self, submission, *, now):
        self.calls.append('poll')
        return None

    def cancel(self, submission):
        self.calls.append('cancel')

    def resume(self, job, submission, *, context, persisted_state, now):
        self.calls.append('resume')
        return submission

    def export_runtime_state(self, submission):
        return dict(submission.runtime_state)


def request(op, **fields):
    return dict(COMMON, operation=op) | fields


def call(sup, req):
    """One authenticated control exchange, as the residency coordinator makes it."""
    client, server = socket.socketpair()
    try:
        threading.Thread(target=transport.send, args=(client, req), daemon=True).start()
        return sup.answer(server)
    finally:
        client.close()
        server.close()


def job(job_id='job_1', body='Summarize the plan', *, message_type='ask', options=None, provider='claude'):
    return NS(job_id=job_id, agent_name='alpha', provider=provider, provider_options=dict(options or {}),
              request=NS(body=body, message_type=message_type))


def ids(control, delivery='job_1'):
    return dict(session_id=control['session_id'], runtime_instance_id=control['runtime_instance_id'],
                delivery_id=delivery)


def control_of(made):
    """What ``worker_control`` hands over: the trusted status of the resident supervisor."""
    current = call(made.sup, request('status'))
    probe = current['probe']
    return dict(socket=str(made.opts['socket']), actor='alpha', launch='launch-1', cwd=str(made.root),
                project_id='proj', signature=SIGNATURE, generation=3, supervisor=os.getpid(),
                supervisor_born=transport.process(os.getpid())[1], child=current['child'], born=current['born'],
                session_id=probe['session_id'], runtime_instance_id=probe['runtime_instance_id'])


@pytest.fixture
def worker(tmp_path):
    root = tmp_path / 'project'
    root.mkdir()
    COMMON['cwd'] = str(root)  # every request names the worker's working directory
    state = root / 'state'
    state.mkdir()
    made = NS(root=root, driver=Driver(state / 'history.json'))
    made.lease = root / 'lease.json'
    made.lease.write_text(json.dumps(dict(ccbd_pid=os.getpid(), mount_state='mounted', generation=3,
                                          project_id='proj')))
    made.opts = dict(provider='fake', actor='alpha', cwd=str(root), home=str(root), state_dir=str(state),
                     argv=['fake-cli'], socket=str(root / 'control.sock'), launch='launch-1', mode='ondemand',
                     project_id='proj')
    made.sup = s.Supervisor(made.driver, made.opts, made.lease, SIGNATURE)
    before = transport.children(os.getpid())
    server = s.listen(made.opts['socket'])
    made.sup.start()
    assert call(made.sup, request('wake', checkpoint=None))['phase'] == 'waking'
    _wait_until(lambda: made.sup.opening is False)
    current = call(made.sup, request('status'))
    assert call(made.sup, request('publish', pid=current['child'], checkpoint=None))['phase'] == 'resident'
    threading.Thread(target=serve, args=(made.sup, server), daemon=True).start()
    made.control = control_of(made)
    yield made
    made.sup.shutdown()
    _wait_until(lambda: not (transport.children(os.getpid()) - before))


def adapter(inner, control, *, private=True):
    """A routed adapter bound to the dispatcher's answer for one Agent."""
    routed = execution.ManagedExecutionAdapter(inner)
    routed.bind_route(NS(private=lambda name: private, control=lambda name, job_id: control, generation=lambda: 3))
    return routed


def finished(worker, delivery='job_1'):
    """Wait until the worker has settled the task, so that the next poll reads its final state."""
    _wait_until(lambda: worker.sup.tasks[delivery].done.is_set())


def service(root, made, control):
    """An execution service bound to the worker, as the dispatcher binds it."""
    root.mkdir(exist_ok=True)
    execution_service = ExecutionService(ProviderExecutionRegistry([Inner()]), clock=lambda: NOW,
                                         state_store=ExecutionStateStore(PathLayout(root)))
    execution_service.bind_residency(NS(private_worker=lambda name: True, worker_control=lambda name, job_id: control),
                                     made.lease)
    return execution_service

def serve(sup, server):
    """The supervisor's control loop. It reports the scripted child's exit by stopping."""
    try:
        sup.serve(server)
    except SystemExit:
        pass


def losing(monkeypatch, *operations):
    """The worker never receives the named requests; every other exchange is real."""
    real = execution._exchange

    def exchange(worker_identity, request_, timeout):
        if request_['operation'] in operations:
            raise execution.AnswerLost('TimeoutError')
        return real(worker_identity, request_, timeout)

    monkeypatch.setattr(execution, '_exchange', exchange)
    return lambda: monkeypatch.setattr(execution, '_exchange', real)


# -- handover -------------------------------------------------------------------------------

def test_registry_routes_only_providers_with_a_worker_driver():
    class Fake(Inner):
        provider = 'fake'

    assert isinstance(ProviderExecutionRegistry([Inner()]).get('claude'), execution.ManagedExecutionAdapter)
    assert isinstance(ProviderExecutionRegistry([Fake()]).get('fake'), Fake)
    assert execution.routable('omp') is False and execution.routable('claude') is True


def test_optional_capabilities_are_offered_only_when_the_ordinary_adapter_has_them():
    class Bare:
        provider = 'claude'

        def start(self, job, *, context, now):
            return Inner().start(job, context=context, now=now)

        def poll(self, submission, *, now):
            return None

    bare = execution.ManagedExecutionAdapter(Bare())
    assert callable(bare.start) and callable(bare.poll)
    assert not any(hasattr(bare, name) for name in ('export_runtime_state', 'resume', 'cancel'))
    full = execution.ManagedExecutionAdapter(Inner())
    assert all(callable(getattr(full, name)) for name in ('export_runtime_state', 'resume', 'cancel'))
    assert not hasattr(full, 'capture_cancel_evidence') and not hasattr(full, 'inject_active_followup')


def test_job_is_handed_to_the_bound_worker_once_and_completes(worker, monkeypatch):
    for name in ('CCB_REPLY_LANG', 'CCB_LANG'):
        monkeypatch.delenv(name, raising=False)
    inner = Inner()
    submission = adapter(inner, worker.control).start(job(), context=None, now=NOW)
    state = submission.runtime_state
    assert inner.calls == [] and state['mode'] == execution.MODE
    assert state['delivery_state'] == 'accepted' and handoff_state_for(state) == ACCEPTED
    assert state['session_id'] == worker.control['session_id'] and state['task_admission'] in ('running', 'completed')
    assert worker.driver.runs == [('CCB_REQ_ID: job_1\n\nSummarize the plan\n\n', 'job_1', False)]
    finished(worker)
    result = adapter(inner, worker.control).poll(submission, now=NOW)
    assert result.decision.status is CompletionStatus.COMPLETED
    assert result.decision.reply == 'echo:CCB_REQ_ID: job_1\n\nSummarize the plan'
    assert result.decision.provider_turn_ref == 'job_1'
    assert [item.kind.value for item in result.items] == ['anchor_seen', 'assistant_final']
    # The result is held by the worker until the daemon owns it.
    assert list(worker.sup.tasks) == ['job_1']
    adapter(inner, worker.control).settled(result.submission)
    assert worker.sup.tasks == {} and list(worker.sup.guard.acked) == ['job_1']


def test_reply_delivery_is_a_reply_task_and_waits_for_its_turn(worker):
    inner = Inner()
    delivered = job(message_type='reply_delivery', body='CCB_REQ_ID: job_1\n\nthe earlier reply')
    submission = adapter(inner, worker.control).start(delivered, context=None, now=NOW)
    assert worker.driver.runs == [('CCB_REQ_ID: job_1\n\nthe earlier reply', 'job_1', True)]  # no second anchor
    assert submission.runtime_state['prompt_sent'] is True
    finished(worker)
    result = adapter(inner, worker.control).poll(submission, now=NOW)
    assert result.decision.status is CompletionStatus.COMPLETED and inner.calls == []


@pytest.mark.parametrize('provider,expected', [
    ('claude', 'CCB_REQ_ID: job_1\n\nbody\n\n'), ('codex', 'CCB_REQ_ID: job_1\n\nbody\n'),
    ('opencode', 'CCB_REQ_ID: job_1\n\nbody\n'), ('pi', 'CCB_REQ_ID: job_1\n\nbody\n'),
])
def test_body_follows_the_provider_anchor_policy_exactly_once(provider, expected, monkeypatch):
    for name in ('CCB_REPLY_LANG', 'CCB_LANG'):
        monkeypatch.delenv(name, raising=False)
    assert execution.task_body(job(body='body', provider=provider), provider) == expected
    prewrapped = 'CCB_REQ_ID: job_1\n\nbody'
    assert execution.task_body(job(body=prewrapped, provider=provider), provider) == prewrapped
    assert execution.task_body(job(body='body', provider=provider, options={'no_wrap': True}), provider) == 'body'
    other = 'CCB_REQ_ID: job_other\n\nbody'
    # Another request's anchor inside the body never replaces this job's own.
    assert execution.task_body(job(body=other, provider=provider), provider) == expected.replace('body', other, 1)


# -- selection and refusal ------------------------------------------------------------------


def test_unselected_agent_keeps_its_ordinary_adapter(worker):
    inner = Inner()
    routed = adapter(inner, None, private=False)
    submission = routed.start(job(), context=None, now=NOW)
    assert inner.calls == ['start'] and 'managed_worker' not in submission.runtime_state
    assert routed.poll(submission, now=NOW) is None and inner.calls == ['start', 'poll']


def test_selected_worker_without_control_ends_unsent_and_never_reaches_the_pane(worker):
    inner = Inner()
    routed = adapter(inner, None)
    submission = routed.start(job(), context=None, now=NOW)
    assert submission.runtime_state['mode'] == 'error'
    assert submission.runtime_state['reason'] == 'managed_worker_unavailable'
    assert handoff_state_for(submission.runtime_state) == UNSENT
    assert routed.poll(submission, now=NOW).decision.status is CompletionStatus.FAILED
    assert inner.calls == [] and worker.driver.runs == [] and worker.sup.tasks == {}


@pytest.mark.parametrize('field,value,reason', [
    ('child', 1, 'managed_worker_changed'), ('runtime_instance_id', 'other', 'managed_worker_changed'),
    ('session_id', 'other', 'managed_worker_changed'), ('supervisor_born', 1, 'managed_worker_changed'),
    ('signature', 'not-a-signature', 'managed_worker_refused'),
])
def test_control_that_is_not_the_live_worker_is_refused_before_any_task(worker, field, value, reason):
    control = dict(worker.control)
    control[field] = control[field] + value if isinstance(value, int) else value
    submission = adapter(Inner(), control).start(job(), context=None, now=NOW)
    assert submission.runtime_state['reason'] == reason
    assert handoff_state_for(submission.runtime_state) == UNSENT
    assert worker.driver.runs == [] and worker.sup.tasks == {}


def test_replayed_delivery_is_read_back_and_never_submitted_twice(worker):
    first = call(worker.sup, request('submit', **ids(worker.control), body='CCB_REQ_ID: job_1\n\nearlier\n\n',
                                      reply=False))
    assert first['state'] == 'running'
    finished(worker)  # the earlier task has settled before the claim is checked
    submission = adapter(Inner(), worker.control).start(job(), context=None, now=NOW)
    state = submission.runtime_state
    assert state['task_admission'] == 'delivery_replayed' and handoff_state_for(state) == SENT
    finished(worker)
    result = adapter(Inner(), worker.control).poll(submission, now=NOW)
    assert result.decision.reply == 'echo:CCB_REQ_ID: job_1\n\nearlier'
    assert len(worker.driver.runs) == 1


# -- uncertain handover ---------------------------------------------------------------------


def test_lost_submit_answer_is_polled_back_and_never_resent(worker, monkeypatch):
    real = execution._exchange

    def lost(worker_identity, request_, timeout):
        answer = real(worker_identity, request_, timeout)
        if request_['operation'] == 'submit':
            raise execution.AnswerLost('TimeoutError')
        return answer

    monkeypatch.setattr(execution, '_exchange', lost)
    submission = adapter(Inner(), worker.control).start(job(), context=None, now=NOW)
    assert submission.runtime_state['task_admission'] == 'unknown_no_replay:TimeoutError'
    assert handoff_state_for(submission.runtime_state) == SENT
    finished(worker)
    result = adapter(Inner(), worker.control).poll(submission, now=NOW)
    assert result.decision.status is CompletionStatus.COMPLETED and len(worker.driver.runs) == 1


def test_task_the_worker_never_held_ends_as_an_unknown_handoff(worker):
    inner = Inner()
    submission = adapter(inner, worker.control).start(job(), context=None, now=NOW)
    orphan = replace(submission, runtime_state=dict(
        submission.runtime_state, delivery_id='job_missing', delivery_state='unknown',
        task_admission='unknown_no_replay:TimeoutError'))
    decision = adapter(inner, worker.control).poll(orphan, now=NOW).decision
    assert decision.status is CompletionStatus.INCOMPLETE and decision.reason == 'dispatch_handoff_unknown'
    assert decision.diagnostics['dispatch_handoff'] == 'unknown' and decision.diagnostics['automatic_retry'] is False
    assert 'was not resent' in decision.reply and len(worker.driver.runs) == 1


def test_bound_worker_replaced_while_the_task_runs_ends_as_an_unknown_result(worker):
    inner = Inner()
    submission = adapter(inner, worker.control).start(job(), context=None, now=NOW)
    state = submission.runtime_state
    other = dict(state['worker'], supervisor_born=state['worker']['supervisor_born'] + 1)
    decision = adapter(inner, worker.control).poll(replace(submission, runtime_state=dict(state, worker=other)),
                                                   now=NOW).decision
    assert decision.status is CompletionStatus.INCOMPLETE and decision.reason == 'managed_result_unknown'
    assert decision.diagnostics['result_unknown'] is True and 'It was not resent' in decision.reply
    assert len(worker.driver.runs) == 1


def test_cancel_interrupts_exactly_that_task_and_releases_it(worker):
    worker.driver.gate.clear()
    inner = Inner()
    submission = adapter(inner, worker.control).start(job(), context=None, now=NOW)
    running = adapter(inner, worker.control).poll(submission, now=NOW)
    assert running.decision is None and running.items[0].kind.value == 'anchor_seen'
    adapter(inner, worker.control).cancel(submission)
    _wait_until(lambda: not worker.sup.tasks)
    assert list(worker.sup.guard.acked) == ['job_1'] and worker.driver.cancelled
    assert worker.driver.revision == ''  # the interrupted task never completed natively


# -- failed tasks ---------------------------------------------------------------------------


@pytest.mark.parametrize('unrecorded,reason,error,turns', [
    (False, 'managed_task_failed', 'fake_driver_error', 0),
    (True, 'managed_turn_unrecorded', 'checkpoint_unrecorded', 1),
], ids=['native_error', 'checkpoint_unrecorded'])
def test_failed_task_is_read_as_a_failed_result_and_acknowledged(worker, monkeypatch, unrecorded, reason, error,
                                                                  turns):
    """A failed task's answer carries its error code beside the task's identity: it is a result, not a refusal."""
    monkeypatch.setattr(s, 'SETTLE_S', 0.2)
    worker.driver.recordable, worker.driver.failure = not unrecorded, '' if unrecorded else 'fake_driver_error'
    inner = Inner()
    submission = adapter(inner, worker.control).start(job(), context=None, now=NOW)
    finished(worker)
    result = adapter(inner, worker.control).poll(submission, now=NOW)
    decision = result.decision
    assert decision.status is CompletionStatus.FAILED and decision.reason == reason
    assert decision.diagnostics['error'] == error and decision.provider_turn_ref == 'job_1'
    assert inner.calls == [] and len(worker.driver.runs) == turns  # the turn ran once at most and was never resent
    assert list(worker.sup.tasks) == ['job_1']  # the worker holds the failed task until the daemon owns the result
    assert adapter(inner, worker.control).settled(result.submission) is True
    assert worker.sup.tasks == {} and list(worker.sup.guard.acked) == ['job_1']


def test_answer_that_is_only_a_reason_code_still_refuses_and_ends_the_task_as_unreadable(worker):
    """The worker holds no task under other ids: a real refusal keeps its meaning and nothing is resent."""
    inner = Inner()
    submission = adapter(inner, worker.control).start(job(), context=None, now=NOW)
    finished(worker)
    other = dict(submission.runtime_state, session_id='sess_other')
    decision = adapter(inner, worker.control).poll(replace(submission, runtime_state=other), now=NOW).decision
    assert decision.status is CompletionStatus.INCOMPLETE and decision.reason == 'managed_result_unknown'
    assert decision.diagnostics['error'] == 'task_mismatch' and 'It was not resent' in decision.reply
    assert list(worker.sup.tasks) == ['job_1'] and len(worker.driver.runs) == 1


def test_answer_bound_to_another_task_is_no_result_and_the_task_is_never_resent(worker, monkeypatch):
    """A result belongs to the task only under the ids the daemon asked with."""
    inner = Inner()
    submission = adapter(inner, worker.control).start(job(), context=None, now=NOW)
    finished(worker)
    real = transport.receive

    def other_delivery(conn, limit=transport.FRAME_LIMIT):
        answer = real(conn, limit)
        return dict(answer, delivery_id='job_other') if answer.get('state') in execution.TASK_STATES else answer

    monkeypatch.setattr(transport, 'receive', other_delivery)
    decision = adapter(inner, worker.control).poll(submission, now=NOW).decision
    assert decision.status is CompletionStatus.INCOMPLETE and decision.reason == 'managed_result_unknown'
    assert decision.diagnostics['error'] == 'managed_answer_invalid' and 'It was not resent' in decision.reply
    assert list(worker.sup.tasks) == ['job_1'] and len(worker.driver.runs) == 1


def test_submit_answer_that_already_reports_the_failure_keeps_the_task_as_sent(worker, monkeypatch):
    """A task may fail before ``submit`` is answered: that answer proves dispatch, never an unsent job."""
    real = transport.receive

    def already_failed(conn, limit=transport.FRAME_LIMIT):
        answer = real(conn, limit)
        return dict(answer, state='failed', error='fake_driver_error') if answer.get('state') == 'running' else answer

    monkeypatch.setattr(transport, 'receive', already_failed)
    state = adapter(Inner(), worker.control).start(job(), context=None, now=NOW).runtime_state
    assert state['prompt_sent'] is True and state['task_admission'] == 'failed'
    assert handoff_state_for(state) == ACCEPTED and len(worker.driver.runs) == 1


# -- the daemon owns the result before the worker forgets it --------------------------------


def test_worker_is_acknowledged_only_after_the_terminal_result_is_persisted(worker, tmp_path, monkeypatch):
    execution_service = service(tmp_path / 'daemon', worker, worker.control)
    execution_service.start(job(), runtime_context=None)
    assert list(worker.sup.tasks) == ['job_1']  # accepted, not yet acknowledged
    events = []
    store = execution_service._state_store
    real_save, real_exchange = store.save, execution._exchange

    def save(state):
        settled = state.pending_decision.status.value if state.pending_decision is not None else 'pending'
        events.append('saved:' + settled)
        return real_save(state)

    def exchange(worker_identity, request_, timeout):
        if request_['operation'] == 'ack':
            events.append('ack')
        return real_exchange(worker_identity, request_, timeout)

    monkeypatch.setattr(store, 'save', save)
    monkeypatch.setattr(execution, '_exchange', exchange)
    finished(worker)
    update, = execution_service.poll()
    assert update.decision.status is CompletionStatus.COMPLETED
    assert events.index('ack') > events.index('saved:completed')
    assert worker.sup.tasks == {} and execution_service.dispatch_handoff_evidence('job_1').state == ACCEPTED


def test_restart_reads_the_task_back_under_the_current_lease_generation(worker, tmp_path):
    service(tmp_path / 'daemon', worker, worker.control).start(job(), runtime_context=None)
    # A replaced daemon: a new adapter, a new lease generation, the same durable task identity.
    worker.lease.write_text(json.dumps(dict(ccbd_pid=os.getpid(), mount_state='mounted', generation=4,
                                           project_id='proj')))
    reborn = service(tmp_path / 'daemon', worker, worker.control)
    assert reborn.restore(job()).status == 'restored'
    finished(worker)
    update, = reborn.poll()
    assert update.decision.status is CompletionStatus.COMPLETED and len(worker.driver.runs) == 1
    assert worker.sup.tasks == {}


def test_unconfirmed_acknowledgement_is_retried(worker, tmp_path, monkeypatch):
    monkeypatch.setattr(execution, '_RELEASE_BACKOFF_S', (0.0,))
    execution_service = service(tmp_path / 'daemon', worker, worker.control)
    execution_service.start(job(), runtime_context=None)
    restore = losing(monkeypatch, 'ack')
    finished(worker)
    update, = execution_service.poll()
    assert update.decision.status is CompletionStatus.COMPLETED and list(worker.sup.tasks) == ['job_1']
    restore()
    assert execution_service.poll() == () and worker.sup.tasks == {}  # retried by the next poll


def test_result_left_by_a_crashed_daemon_is_acknowledged_after_restore(worker, tmp_path, monkeypatch):
    execution_service = service(tmp_path / 'daemon', worker, worker.control)
    execution_service.start(job(), runtime_context=None)
    restore = losing(monkeypatch, 'ack')
    finished(worker)
    execution_service.poll()
    assert list(worker.sup.tasks) == ['job_1']  # the result is durable, the worker was never told
    restore()
    reborn = service(tmp_path / 'daemon', worker, worker.control)
    assert reborn.restore(job()).status == 'replay_pending'  # durable items and result, no provider I/O
    update, = reborn.poll()
    assert update.decision.status is CompletionStatus.COMPLETED and list(worker.sup.tasks) == ['job_1']
    reborn.finish('job_1')  # the dispatcher applied the result: now the worker is told
    assert worker.sup.tasks == {} and len(worker.driver.runs) == 1


def test_confirmed_cancel_leaves_no_cleanup_record(worker, tmp_path):
    worker.driver.gate.clear()
    execution_service = service(tmp_path / 'daemon', worker, worker.control)
    execution_service.start(job(), runtime_context=None)
    execution_service.cancel('job_1')
    assert worker.sup.tasks == {} and worker.driver.cancelled
    assert execution_service._state_store.list_cleanup() == []


def test_native_failure_reaches_the_dispatcher_and_releases_the_worker(worker, tmp_path):
    worker.driver.failure = 'fake_driver_error'
    execution_service = service(tmp_path / 'daemon', worker, worker.control)
    execution_service.start(job(), runtime_context=None)
    finished(worker)
    update, = execution_service.poll()
    assert update.decision.status is CompletionStatus.FAILED and update.decision.reason == 'managed_task_failed'
    assert worker.sup.tasks == {} and list(worker.sup.guard.acked) == ['job_1'] and worker.driver.runs == []


def test_cancel_of_a_task_that_already_failed_natively_releases_it(worker, tmp_path):
    worker.driver.failure = 'fake_driver_error'
    execution_service = service(tmp_path / 'daemon', worker, worker.control)
    execution_service.start(job(), runtime_context=None)
    finished(worker)
    execution_service.cancel('job_1')
    assert worker.sup.tasks == {} and worker.driver.runs == []
    assert execution_service._state_store.list_cleanup() == []


def test_cancel_cleanup_outlives_the_daemon_and_is_finished_without_resubmitting(worker, tmp_path, monkeypatch):
    worker.driver.gate.clear()
    execution_service = service(tmp_path / 'daemon', worker, worker.control)
    execution_service.start(job(), runtime_context=None)
    restore = losing(monkeypatch, 'cancel', 'ack')  # the daemon dies before the worker hears the cancel
    execution_service.cancel('job_1')
    assert worker.sup.tasks['job_1'].state == 'running'  # the native task was never interrupted
    record, = execution_service._state_store.list_cleanup()
    assert (record['job_id'], record['cleanup']['cancel']) == ('job_1', True)
    assert execution_service._state_store.load('job_1') is None  # the execution state itself is gone
    restore()
    reborn = service(tmp_path / 'daemon', worker, worker.control)  # a new daemon with new adapters
    assert reborn.poll() == ()  # nothing is resubmitted and no terminal is republished
    assert worker.sup.tasks == {} and worker.driver.cancelled and worker.driver.runs == []
    assert reborn._state_store.list_cleanup() == []


def test_acknowledgement_owed_by_a_finished_job_outlives_its_execution_state(worker, tmp_path, monkeypatch):
    execution_service = service(tmp_path / 'daemon', worker, worker.control)
    execution_service.start(job(), runtime_context=None)
    restore = losing(monkeypatch, 'ack')
    finished(worker)
    execution_service.poll()
    execution_service.finish('job_1')
    assert execution_service._state_store.load('job_1') is None
    record, = execution_service._state_store.list_cleanup()
    assert (record['job_id'], record['cleanup']['cancel']) == ('job_1', False)
    restore()
    reborn = service(tmp_path / 'daemon', worker, worker.control)
    assert reborn.poll() == () and worker.sup.tasks == {} and len(worker.driver.runs) == 1
    assert reborn._state_store.list_cleanup() == []


def test_cleanup_record_no_adapter_owns_is_dropped(worker, tmp_path):
    execution_service = service(tmp_path / 'daemon', worker, worker.control)
    execution_service._state_store.save_cleanup(dict(job_id='job_x', provider='claude', cleanup=dict(cancel=True)))
    assert execution_service.poll() == () and execution_service._state_store.list_cleanup() == []


def test_dispatcher_binds_its_residency_coordinator(tmp_path):
    context = _bootstrap(tmp_path / 'project')
    layout = PathLayout(tmp_path)
    config = _config('claude')
    registry = AgentRegistry(layout, config)
    registry.upsert(_runtime('claude', context, layout))
    bound = []
    execution_service = NS(bind_residency=lambda *args: bound.append(args))
    dispatcher = JobDispatcher(layout, config, registry, execution_service=execution_service, clock=lambda: NOW)
    try:
        assert bound == [(dispatcher._residency, layout.ccbd_lease_path)]
    finally:
        dispatcher._residency.close()


def test_route_reads_a_double_coordinator_and_the_lease_per_call(tmp_path):
    lease = tmp_path / 'lease.json'
    double = NS(private_worker=lambda name: name == 'alpha', worker_control=lambda name, job_id: dict(job=job_id))
    route = residency_route.ResidencyRoute(double, lease)
    assert route.private('alpha') is True and route.private('beta') is False
    assert route.control('alpha', 'job_1') == dict(job='job_1')
    assert route.generation() is None
    lease.write_text('{"generation": 7}')
    assert route.generation() == 7
    lease.write_text('{')
    assert route.generation() is None
    broken = residency_route.ResidencyRoute(NS(), lease)
    assert broken.private('alpha') is False and broken.control('alpha', 'job_1') is None
