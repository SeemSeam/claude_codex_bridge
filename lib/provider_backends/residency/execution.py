"""Execution channel between the daemon and an Agent's residency worker.

An Agent selected for a worker (``CCB_RESIDENCY=auto|ondemand``) has no
interactive provider pane: its tmux pane is the supervisor, which reads no
input. A job for such an Agent therefore never reaches the Provider through
terminal I/O. :class:`ManagedExecutionAdapter` wraps the Provider's ordinary
execution adapter and, for exactly those jobs, speaks the supervisor's task
protocol over its control socket instead:

* ``start``   asks the residency route for the worker's control identity,
              confirms it against a live ``status`` and hands the task over
              with one ``submit``. The native session and runtime instance
              named on every later request come from that status alone.
* ``poll``    reads the task back by its delivery id. A task that was handed
              over is only ever polled, never submitted a second time.
* ``cancel``  interrupts exactly that task.
* ``settled`` acknowledges a task whose result is durable, so the worker may
              forget it and may hibernate; an acknowledgement the worker did
              not confirm is repeated.

A selected worker never falls back to the pane adapter: whatever keeps a job
from the worker ends it as provably unsent or as an outcome CCB cannot prove.
An Agent that is not selected keeps its ordinary adapter untouched, and only
the Providers in ``MANAGED_EXECUTION_PROVIDERS`` are wrapped at all.
"""
from __future__ import annotations

from collections import OrderedDict
from dataclasses import replace
import re
import socket
import threading
import time

from completion.models import (
    CompletionConfidence,
    CompletionDecision,
    CompletionItemKind,
    CompletionSourceKind,
    CompletionStatus,
)
from provider_execution.active_runtime.polling_runtime.result import runtime_error_result
from provider_execution.base import ProviderPollResult, ProviderSubmission
from provider_execution.common_runtime.items import build_item
from provider_execution.common_runtime.options import no_wrap_requested
from provider_execution.dispatch_handoff import UNKNOWN, handoff_unknown_reply
from provider_execution.followups import ActiveFollowupResult, unsupported_active_followup_capability
from provider_backends.residency import transport

# Providers whose worker driver runs a native task to its confirmed completion.
MANAGED_EXECUTION_PROVIDERS = frozenset({'claude', 'codex', 'opencode', 'pi'})
MODE = 'managed_worker'
SOURCE_KIND = CompletionSourceKind.STRUCTURED_RESULT_STREAM
BODY_LIMIT = 1024 * 1024  # the supervisor's bound for one task
CALL_TIMEOUT_S = 20.0
CANCEL_TIMEOUT_S = 16.0
TASK_STATES = frozenset({'running', 'completed', 'failed', 'cancelled', 'unknown'})
RELEASED_STATES = frozenset({'acked', 'unknown'})
SETTLED_STATES = frozenset({'completed', 'failed', 'cancelled'})  # a task the worker reported as finished
# Refusals of ``submit``, by what they prove about the claim.
_CHANGED = frozenset({'instance_mismatch', 'session_mismatch'})
_NOT_READY = frozenset({'transition_denied', 'not_ready', 'session_unbound'})
_INVALID = frozenset({'body_invalid', 'reply_invalid', 'delivery_id_invalid', 'request_fields',
                      'request_invalid'})
# Refusals of a task request that prove the worker holds no such task under these ids.
_LOST = frozenset({'denied', 'task_mismatch', 'delivery_id_invalid'})
_TEXT_KEYS = ('socket', 'actor', 'launch', 'cwd', 'project_id', 'signature')
_PID_KEYS = ('supervisor', 'supervisor_born', 'child', 'born')
TASK_KEYS = ('session_id', 'runtime_instance_id', 'delivery_id')
_IDENTIFIER = re.compile(r'[^\x00-\x20\x7f]{1,256}\Z')
_SIGNATURE = re.compile(r'[A-Za-z0-9_-]{8,128}\Z')
_RELEASE_BACKOFF_S = (1.0, 2.0, 4.0, 8.0, 16.0, 32.0, 60.0)
SETTLE_WAIT_S = 2.0  # how long one release waits for an interrupted task to publish its settled state
SETTLE_POLL_S = 0.02
_REMEMBERED_RELEASES = 256
# Methods the execution service probes for one by one: each is offered only when the ordinary adapter has it.
_OPTIONAL = ('export_runtime_state', 'resume', 'cancel', 'capture_cancel_evidence', 'active_followup_capability',
             'inject_active_followup')


class WorkerUnreachable(ConnectionError):
    """No supervisor answers at the worker's socket; nothing was written."""


class WorkerChanged(PermissionError):
    """Another process answered, or its child is not the one the control identity names."""


class AnswerLost(ConnectionError):
    """The request was written but its answer was not read: the outcome is unknown."""


def routable(provider: object) -> bool:
    """Whether a job for this Provider may ever be handed to a residency worker."""
    provider = str(provider or '').strip().lower()
    if provider not in MANAGED_EXECUTION_PROVIDERS:
        return False
    from provider_backends.residency import policy

    return policy.supported(provider)


def task_body(job, provider: str) -> str:
    """The text the Provider's ordinary execution types into its pane.

    The request anchor (``CCB_REQ_ID``) is the job id and appears once: a
    body that already carries it, or a job that asked for ``no_wrap``, is sent
    exactly as written.
    """
    body = str(getattr(getattr(job, 'request', None), 'body', '') or '')
    if no_wrap_requested(getattr(job, 'provider_options', None)) or _carries(body, str(job.job_id)):
        return body
    return _wrapper(provider)(body, str(job.job_id))


def _wrapper(provider: str):
    """The anchor wrapper of the Provider's real CLI, in the form used when completion is native."""
    if provider == 'claude':
        from provider_backends.claude.protocol import wrap_claude_turn_prompt

        return wrap_claude_turn_prompt
    if provider == 'codex':
        from provider_core.protocol import wrap_codex_turn_prompt

        return wrap_codex_turn_prompt
    if provider == 'opencode':
        from provider_backends.opencode.protocol import wrap_opencode_prompt

        return wrap_opencode_prompt
    from provider_backends.native_cli_support.prompt import wrap_native_prompt

    return wrap_native_prompt


def _carries(body: str, anchor: str) -> bool:
    line = re.compile(r'(?mi)^[ \t]*CCB_REQ_ID:[ \t]*`?' + re.escape(anchor) + r'`?[ \t]*\r?$')
    return line.search(body) is not None


def _reply_delivery(job) -> bool:
    """A reply delivery is a task for the Agent's current turn, never a new ask."""
    from ccbd.services.dispatcher_runtime.reply_delivery_runtime.common import is_reply_delivery_job

    return is_reply_delivery_job(job)


# -- control socket ------------------------------------------------------------------------


def _identifier(value) -> bool:
    return isinstance(value, str) and _IDENTIFIER.fullmatch(value) is not None


def _worker(control) -> dict | None:
    """The bound supervisor of a control record, or None when the record is not one."""
    if not isinstance(control, dict):
        return None
    if not all(isinstance(control.get(key), str) and control[key] and control[key].strip() == control[key]
               for key in _TEXT_KEYS):
        return None
    if (not control['socket'].startswith('/') or not _SIGNATURE.fullmatch(control['signature'])
            or not all(type(control.get(key)) is int and control[key] > 0 for key in _PID_KEYS)):
        return None
    generation = control.get('generation')
    worker = dict({key: control[key] for key in _TEXT_KEYS + _PID_KEYS},
                  generation=generation if type(generation) is int else None)
    # A control that may take a task names the native session; a persisted one always does.
    for key in TASK_KEYS[:2]:
        if _identifier(control.get(key)):
            worker[key] = control[key]
    return worker


def _request(worker: dict, operation: str, generation, **fields) -> dict:
    return dict(operation=operation, signature=worker['signature'], actor=worker['actor'], launch=worker['launch'],
                cwd=worker['cwd'], generation=generation, project_id=worker['project_id'], **fields)


def _exchange(worker: dict, request: dict, timeout: float) -> dict:
    """One request over a fresh connection to the bound supervisor.

    ``WorkerUnreachable`` is raised before anything is written, ``WorkerChanged`` when the answering
    process is not the bound supervisor, and ``AnswerLost`` once the request was written but its
    answer was not read. A refusal is a reason code and nothing else, raised as ``Refused``. The result
    of a task that failed carries its error code beside the task's identity: it is returned like any
    other result, for the caller to check against the ids it asked with.
    """
    try:
        conn = socket.socket(socket.AF_UNIX)
    except OSError as exc:
        raise AnswerLost('socket_unavailable') from exc
    with conn:
        conn.settimeout(timeout)
        try:
            conn.connect(worker['socket'])
        except OSError as exc:
            raise WorkerUnreachable('worker_gone') from exc
        try:
            pid = transport.peer(conn)
            born = transport.process(pid)[1]
        except PermissionError as exc:
            raise WorkerChanged('owner_conflict') from exc
        except ProcessLookupError as exc:
            raise WorkerUnreachable('worker_gone') from exc
        if pid != worker['supervisor'] or born != worker['supervisor_born']:
            raise WorkerChanged('owner_conflict')
        try:
            transport.send(conn, request)
            response = transport.receive(conn)
        except (OSError, ValueError) as exc:
            raise AnswerLost(type(exc).__name__) from exc
    if set(response) == {'error'}:  # a reason code alone refuses; a failed task's result carries its own
        raise transport.Refused(str(response['error']))
    return response


def _status_problem(status: dict, worker: dict) -> str:
    """Why a ``status`` answer does not prove the claimed worker is resident, or '' when it does."""
    child, born, probe, checkpoint = (status.get('child'), status.get('born'), status.get('probe'),
                                      status.get('checkpoint'))
    shaped = (status.get('phase') == 'resident' and type(child) is int and type(born) is int
              and isinstance(probe, dict) and type(probe.get('idle')) is bool
              and isinstance(probe.get('reason'), str) and isinstance(probe.get('revision'), str)
              and _identifier(probe.get('session_id')) and _identifier(probe.get('runtime_instance_id'))
              and (checkpoint is None or isinstance(checkpoint, dict)))
    if not shaped:
        return 'managed_worker_changed'
    if not (child == worker['child'] and born == worker['born'] and probe.get('pid') == child
            and probe['session_id'] == worker['session_id']
            and probe['runtime_instance_id'] == worker['runtime_instance_id']):
        return 'managed_worker_changed'
    try:
        if transport.process(child) != (worker['supervisor'], born):
            return 'managed_worker_changed'
    except ProcessLookupError:
        return 'managed_worker_changed'
    # A fresh session without durable history may take its first task on the worker's ingress proof.
    if probe['idle'] is not True and not (checkpoint is None and probe.get('ingress_ready') is True):
        return 'managed_worker_not_ready'
    return ''


def _bound(answer: dict, ids: dict) -> bool:
    return all(answer.get(key) == value for key, value in ids.items())


# -- the adapter ---------------------------------------------------------------------------


class _Release:
    """One task the worker may forget once it confirms the acknowledgement."""

    __slots__ = ('job_id', 'key', 'worker', 'ids', 'cancel', 'attempts', 'due')

    def __init__(self, worker: dict, ids: dict, *, cancel: bool) -> None:
        self.job_id = ids['delivery_id']
        self.key = (worker['socket'], self.job_id)
        self.worker, self.ids = dict(worker), dict(ids)
        self.cancel, self.attempts, self.due = cancel, 0, 0.0


class ManagedExecutionAdapter:
    """A Provider's execution adapter that also serves its Agent's residency worker.

    Every method first asks the submission: a job handed to a worker is served
    here, anything else by the ordinary adapter, unchanged.
    """

    def __init__(self, inner) -> None:
        self._inner = inner
        self._route = None
        self._lock = threading.Lock()
        self._releases: OrderedDict[tuple, _Release] = OrderedDict()
        self._released: OrderedDict[tuple, None] = OrderedDict()
        for name in _OPTIONAL:
            if callable(getattr(inner, name, None)):
                setattr(self, name, getattr(self, '_' + name))

    def __getattr__(self, name: str):
        return getattr(self._inner, name)

    def bind_route(self, route) -> None:
        """The dispatcher's residency route; without one no job is ever handed to a worker."""
        self._route = route

    def start(self, job, *, context, now) -> ProviderSubmission:
        selected, control = self._control(job)
        if not selected:
            return self._inner.start(job, context=context, now=now)
        return self._start(job, control, now)

    def poll(self, submission: ProviderSubmission, *, now) -> ProviderPollResult | None:
        if not submission.runtime_state.get('managed_worker'):
            return self._inner.poll(submission, now=now)
        return self._poll(submission, now)

    def _cancel(self, submission: ProviderSubmission) -> bool:
        """Interrupt the task; False while the worker has not confirmed that it let go of it."""
        if not submission.runtime_state.get('managed_worker'):
            return self._inner.cancel(submission) is not False
        release = _release_of(submission.runtime_state, cancel=True)
        return True if release is None else self._hold(release)

    def _resume(self, job, submission: ProviderSubmission, *, context, persisted_state, now):
        if not submission.runtime_state.get('managed_worker'):
            return self._inner.resume(job, submission, context=context, persisted_state=persisted_state, now=now)
        # The task was handed to one worker instance. It is only ever read back.
        return replace(submission, runtime_state=dict(submission.runtime_state)) if _resumable(submission) else None

    def _export_runtime_state(self, submission: ProviderSubmission) -> dict[str, object]:
        if not submission.runtime_state.get('managed_worker'):
            return self._inner.export_runtime_state(submission)
        return dict(submission.runtime_state)

    def _capture_cancel_evidence(self, submission: ProviderSubmission, *, now) -> CompletionDecision | None:
        if not submission.runtime_state.get('managed_worker'):
            return self._inner.capture_cancel_evidence(submission, now=now)
        result = self._poll(submission, now)
        decision = None if result is None else result.decision
        if decision is not None and decision.terminal and str(decision.reply or '').strip():
            return decision
        return None

    def _active_followup_capability(self, submission: ProviderSubmission):
        if not submission.runtime_state.get('managed_worker'):
            return self._inner.active_followup_capability(submission)
        return unsupported_active_followup_capability('managed_worker_has_no_active_injection',
                                                      mechanism='managed_worker_task_channel')

    def _inject_active_followup(self, submission: ProviderSubmission, *, request, now) -> ActiveFollowupResult:
        if not submission.runtime_state.get('managed_worker'):
            return self._inner.inject_active_followup(submission, request=request, now=now)
        return ActiveFollowupResult(submission=submission, status='rejected',
                                    reason='managed_worker_has_no_active_injection', mechanism='unsupported')

    def settled(self, submission: ProviderSubmission) -> bool:
        """The terminal result of this submission is durable: the worker may forget the task.

        False while the worker has not confirmed that.
        """
        release = _release_of(submission.runtime_state)
        return True if release is None else self._hold(release)

    def cleanup_intent(self, submission: ProviderSubmission) -> dict | None:
        """The cleanup this submission still owes the worker, in the form ``adopt_cleanup`` takes back."""
        release = _release_of(submission.runtime_state, cancel=True)
        return None if release is None else dict(worker=release.worker, ids=release.ids, cancel=release.cancel)

    def adopt_cleanup(self, cleanup) -> bool:
        """Take back a persisted cleanup intent, from this or an earlier daemon; False when it is not ours."""
        if not isinstance(cleanup, dict) or type(cleanup.get('cancel')) is not bool:
            return False
        worker, ids = _worker(cleanup.get('worker')), cleanup.get('ids')
        if (worker is None or not isinstance(ids, dict) or set(ids) != set(TASK_KEYS)
                or not all(_identifier(value) for value in ids.values())):
            return False
        self._remember(_Release(worker, ids, cancel=cleanup['cancel']))
        return True

    def retry_settled(self) -> tuple[str, ...]:
        """Repeat every release the worker has not confirmed and that is due; name the ones it confirmed."""
        with self._lock:
            now = time.monotonic()
            due = [release for release in self._releases.values() if release.due <= now]
        confirmed = []
        for release in due:
            if _release(self, release):
                confirmed.append(release.job_id)
                with self._lock:
                    if self._releases.pop(release.key, None) is release:
                        self._released[release.key] = None
                        while len(self._released) > _REMEMBERED_RELEASES:
                            self._released.popitem(last=False)
                continue
            release.attempts += 1
            release.due = time.monotonic() + _RELEASE_BACKOFF_S[min(release.attempts, len(_RELEASE_BACKOFF_S) - 1)]
        return tuple(confirmed)

    # -- worker channel --------------------------------------------------------------------

    def _control(self, job) -> tuple[bool, dict | None]:
        """``(selected, control)``: whether the Agent's pane is a worker, and the control that may take this job."""
        route = self._route
        name = str(job.agent_name)
        if route is None or not route.private(name):
            return False, None
        return True, _worker(route.control(name, job.job_id))

    def _generation(self, worker: dict):
        """The lease generation the supervisor currently answers under."""
        generation = None if self._route is None else self._route.generation()
        return generation if generation is not None else worker['generation']

    def _start(self, job, control: dict | None, now: str) -> ProviderSubmission:
        provider = str(job.provider or '').strip().lower()
        unsent = lambda reason, error: _unsent(job, provider, now, reason, error)  # noqa: E731
        if control is None or not (_identifier(control.get('session_id'))
                                   and _identifier(control.get('runtime_instance_id'))):
            # Only the claim may be missing here: the Agent stays a worker for this job.
            return unsent('managed_worker_unavailable', 'no claimable worker control')
        worker = dict(control, session_id=control['session_id'], runtime_instance_id=control['runtime_instance_id'])
        try:
            status = _exchange(worker, _request(worker, 'status', self._generation(worker)), CALL_TIMEOUT_S)
        except transport.Refused as exc:
            return unsent('managed_worker_refused', exc.reason)
        except WorkerUnreachable:
            return unsent('managed_worker_unreachable', 'status unanswered')
        except WorkerChanged:
            return unsent('managed_worker_changed', 'another process answers at the worker socket')
        except AnswerLost as exc:
            return unsent('managed_worker_unanswered', exc.args[0])  # ``status`` carries no task.
        problem = _status_problem(status, worker)
        if problem:
            return unsent(problem, 'status does not confirm the claimed worker')
        body = task_body(job, provider)
        if not body.strip() or len(body.encode('utf-8', 'replace')) > BODY_LIMIT:
            return unsent('managed_body_invalid', 'empty body or more than one MiB')
        state = _state(job, provider, worker, now)
        state['reply'] = reply = _reply_delivery(job)
        ids = {key: state[key] for key in TASK_KEYS}
        # Recorded before the task leaves: a lost answer must never read as unsent.
        state.update(prompt_sent=True, prompt_sent_at=now, delivery_state='unknown',
                     task_admission='unknown_no_replay')
        try:
            answer = _exchange(worker, _request(worker, 'submit', self._generation(worker), body=body, reply=reply,
                                                **ids), CALL_TIMEOUT_S)
        except transport.Refused as exc:
            if exc.reason != 'delivery_replayed':
                return unsent(_refusal(exc.reason), exc.reason)
            state['task_admission'] = 'delivery_replayed'  # the worker knows it: read back, never sent again
        except WorkerUnreachable:
            return unsent('managed_worker_unreachable', 'the worker stopped answering before the task was written')
        except WorkerChanged:
            return unsent('managed_worker_changed', 'another process answers at the worker socket')
        except AnswerLost as exc:
            state['task_admission'] = 'unknown_no_replay:' + exc.args[0]
        else:
            if _bound(answer, ids) and answer.get('state') in TASK_STATES - {'unknown'}:
                state.update(task_admission=answer['state'], delivery_state='accepted', anchor_seen=True)
            else:
                state['task_admission'] = 'unbound_answer'
        return ProviderSubmission(
            job_id=job.job_id, agent_name=job.agent_name, provider=provider, accepted_at=now, ready_at=now,
            source_kind=SOURCE_KIND, reply='', status=CompletionStatus.INCOMPLETE, reason='in_progress',
            confidence=CompletionConfidence.OBSERVED,
            diagnostics={'provider': provider, 'mode': MODE, 'delivery_id': job.job_id,
                         'session_id': worker['session_id'], 'runtime_instance_id': worker['runtime_instance_id']},
            runtime_state=state,
        )

    def _poll(self, submission: ProviderSubmission, now: str) -> ProviderPollResult | None:
        state = dict(submission.runtime_state)
        if state.get('mode') == 'error':
            return runtime_error_result(submission, now=now, reason=str(state.get('reason') or MODE),
                                        error=str(state.get('error') or ''))
        worker, ids = _worker(state.get('worker')), {key: state.get(key) for key in TASK_KEYS}
        if worker is None or not all(_identifier(value) for value in ids.values()):
            return _unknown(submission, state, now, 'managed_state_invalid')
        try:
            answer = _exchange(worker, _request(worker, 'poll', self._generation(worker), **ids), CALL_TIMEOUT_S)
        except transport.Refused as exc:
            if exc.reason not in _LOST:
                return None
            return _unknown(submission, state, now, exc.reason)
        except AnswerLost:
            return None  # A poll carries nothing; the next one reads the task.
        except (WorkerUnreachable, WorkerChanged) as exc:
            # The worker that was given the task is gone, and with it every record of the outcome.
            return _unknown(submission, state, now, str(exc))
        if not _bound(answer, ids) or answer.get('state') not in TASK_STATES or not isinstance(answer.get('text'), str):
            return _unknown(submission, state, now, 'managed_answer_invalid')
        kind = answer['state']
        if kind == 'unknown':
            return _unknown(submission, state, now, 'unknown_delivery')
        items = ()
        if not state.get('anchor_emitted'):
            # The worker holds the task under these ids: that is the native acceptance.
            state.update(anchor_emitted=True, delivery_state='accepted', anchor_seen=True)
            items = (_item(submission, state, now, CompletionItemKind.ANCHOR_SEEN, {'source': 'managed_task_accepted'}),)
        if kind == 'running':
            return ProviderPollResult(submission=replace(submission, runtime_state=state), items=items) if items else None
        state['managed_state'] = kind
        if kind == 'completed':
            text = _clean(answer['text'], str(state.get('request_anchor') or submission.job_id))
            if text:
                items += (_item(submission, state, now, CompletionItemKind.ASSISTANT_FINAL, {
                    'text': text, 'reply': text, 'final_answer': text, 'turn_id': submission.job_id}),)
            decision = CompletionDecision(
                terminal=True, status=CompletionStatus.COMPLETED, reason='managed_task_completed',
                confidence=CompletionConfidence.EXACT, reply=text, anchor_seen=True, reply_started=bool(text),
                reply_stable=True, provider_turn_ref=ids['delivery_id'], source_cursor=None, finished_at=now,
                diagnostics=_native(state),
            )
        else:
            failed = kind == 'failed'
            decision = CompletionDecision(
                terminal=True, status=CompletionStatus.FAILED if failed else CompletionStatus.CANCELLED,
                reason='managed_turn_unrecorded' if answer.get('error') == 'checkpoint_unrecorded'
                else 'managed_task_failed' if failed else 'managed_task_cancelled',
                confidence=CompletionConfidence.EXACT, reply='', anchor_seen=True, reply_started=False,
                reply_stable=False, provider_turn_ref=ids['delivery_id'], source_cursor=None, finished_at=now,
                diagnostics=dict(_native(state), error=str(answer.get('error') or '')),
            )
        return ProviderPollResult(submission=replace(submission, runtime_state=state, reply=str(state.get('reply_buffer') or '')),
                                  items=items, decision=decision)

    def _hold(self, release: _Release) -> bool:
        """Ask for this release now; False while the worker has not confirmed it."""
        self._remember(release)
        self.retry_settled()
        with self._lock:
            return release.key not in self._releases

    def _remember(self, release: _Release) -> None:
        with self._lock:
            if release.key not in self._released and release.key not in self._releases:
                self._releases[release.key] = release


def _release(adapter: ManagedExecutionAdapter, release: _Release) -> bool:
    """True when nothing of this task remains with the worker, or could remain."""
    worker, ids = release.worker, release.ids
    generation = adapter._generation(worker)
    try:
        if release.cancel:
            answer = _exchange(worker, _request(worker, 'cancel', generation, **ids), CANCEL_TIMEOUT_S)
            deadline = time.monotonic() + SETTLE_WAIT_S
            # The worker has interrupted the task; its settled state is published moments later.
            while answer.get('state') == 'running' and time.monotonic() < deadline:
                time.sleep(SETTLE_POLL_S)
                answer = _exchange(worker, _request(worker, 'poll', generation, **ids), CALL_TIMEOUT_S)
            if answer.get('state') == 'running':
                return False  # Still settling; the same task is asked again later.
        answer = _exchange(worker, _request(worker, 'ack', generation, **ids), CALL_TIMEOUT_S)
    except transport.Refused as exc:
        return exc.reason in ('task_mismatch', 'delivery_id_invalid')  # the worker holds no such task of ours
    except (WorkerUnreachable, WorkerChanged):
        return True  # The worker that held the task is gone; nothing retains it.
    except AnswerLost:
        return False  # Unconfirmed: asked again.
    return answer.get('state') in RELEASED_STATES and _bound(answer, ids)


def _resumable(submission: ProviderSubmission) -> bool:
    state = submission.runtime_state
    return (bool(state.get('prompt_sent')) and _worker(state.get('worker')) is not None
            and all(_identifier(state.get(key)) for key in TASK_KEYS))


def _release_of(state: dict, *, cancel: bool = False) -> _Release | None:
    """The release a handed-over task still needs, or None when the state names no such task.

    A task the worker already reported as finished has nothing left to interrupt: it only waits to be forgotten.
    """
    worker, ids = _worker(state.get('worker')), {key: state.get(key) for key in TASK_KEYS}
    if (not state.get('prompt_sent') or worker is None
            or not all(_identifier(value) for value in ids.values())):
        return None
    return _Release(worker, ids, cancel=cancel and state.get('managed_state') not in SETTLED_STATES)


def _state(job, provider: str, worker: dict, now: str) -> dict:
    return {
        'mode': MODE, 'provider': provider, 'managed_worker': True, 'worker': dict(worker),
        'delivery_id': str(job.job_id), 'session_id': worker['session_id'],
        'runtime_instance_id': worker['runtime_instance_id'], 'request_anchor': str(job.job_id),
        'prompt_sent': False, 'prompt_sent_at': '', 'delivery_state': '', 'task_admission': '',
        'started_at': now, 'next_seq': 1, 'anchor_emitted': False, 'anchor_seen': False, 'reply_buffer': '',
    }


def _unsent(job, provider: str, now: str, reason: str, error: str) -> ProviderSubmission:
    """A submission that proves nothing was dispatched: no task ever reached a worker."""
    return ProviderSubmission(
        job_id=job.job_id, agent_name=job.agent_name, provider=provider, accepted_at=now, ready_at=now,
        source_kind=SOURCE_KIND, reply='',
        diagnostics={'provider': provider, 'mode': 'error', 'reason': reason, 'error': error},
        runtime_state={'mode': 'error', 'managed_worker': True, 'reason': reason, 'error': error,
                       'prompt_sent': False, 'next_seq': 1},
    )


def _refusal(reason: str) -> str:
    if reason in _CHANGED:
        return 'managed_worker_changed'
    if reason in _NOT_READY:
        return 'managed_worker_not_ready'
    if reason == 'task_in_flight':
        return 'managed_worker_busy'
    return 'managed_request_invalid' if reason in _INVALID else 'managed_worker_refused'


def _clean(text: str, anchor: str) -> str:
    """The final assistant text without protocol marker lines."""
    from provider_backends.native_cli_support.prompt import clean_native_reply

    return clean_native_reply(text, anchor)


def _item(submission: ProviderSubmission, state: dict, now: str, kind, payload: dict):
    seq = int(state.get('next_seq') or 1)
    state['next_seq'] = seq + 1
    return build_item(submission, kind=kind, timestamp=now, seq=seq, payload=payload)


def _native(state: dict) -> dict:
    return {'managed_worker': True, 'native_task': True, 'business_processing_complete': True,
            'delivery_id': state.get('delivery_id'), 'session_id': state.get('session_id'),
            'runtime_instance_id': state.get('runtime_instance_id')}


def _unknown(submission: ProviderSubmission, state: dict, now: str, detail: str) -> ProviderPollResult:
    """The task's outcome can no longer be observed. It ends visibly and is never sent again.

    A task the worker was seen holding is a lost result; one whose handover was never
    confirmed is an unknown handoff in the sense of ``dispatch_handoff``.
    """
    accepted = state.get('delivery_state') == 'accepted'
    state['managed_state'] = 'unknown'
    if accepted:
        reason = 'managed_result_unknown'
        reply = (f'The result of job {submission.job_id} to agent \'{submission.agent_name}\' is unknown: '
                 'the worker that was running it can no longer be read, so the task may be running or already '
                 'finished there. It was not resent. Inspect the agent before resending; resending may '
                 'duplicate its side effects.')
        diagnostics = dict(_native(state), result_unknown=True, automatic_retry=False, delivery_retryable=False)
    else:
        reason = 'dispatch_handoff_unknown'
        reply = handoff_unknown_reply(submission, actor='agent')
        diagnostics = {'dispatch_handoff': UNKNOWN, 'dispatch_handoff_evidence': UNKNOWN, 'automatic_retry': False,
                       'delivery_retryable': False}
    diagnostics['error'] = detail
    return ProviderPollResult(
        submission=replace(submission, runtime_state=state),
        decision=CompletionDecision(
            terminal=True, status=CompletionStatus.INCOMPLETE, reason=reason,
            confidence=CompletionConfidence.DEGRADED, reply=reply, anchor_seen=bool(state.get('anchor_emitted')),
            reply_started=False, reply_stable=False, provider_turn_ref=state.get('delivery_id'), source_cursor=None,
            finished_at=now, diagnostics=diagnostics,
        ),
    )


__all__ = [
    'MANAGED_EXECUTION_PROVIDERS', 'MODE', 'AnswerLost', 'ManagedExecutionAdapter', 'WorkerChanged',
    'WorkerUnreachable', 'routable', 'task_body',
]
