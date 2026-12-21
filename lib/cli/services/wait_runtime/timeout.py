from __future__ import annotations

import shlex

from message_bureau.control_queue_runtime.ack import TERMINAL_ATTEMPT_STATES

from .policy import resolve_quorum
from .replies import latest_attempt_map, latest_replies

# Only an attempt in this set can no longer produce its reply; its job's status never decides that.
_ENDED_ATTEMPTS = frozenset(state.value for state in TERMINAL_ATTEMPT_STATES)


class WaitTimeoutError(RuntimeError):
    """A bounded wait ended before its quorum replied.

    A wait only reads its target: the timeout never cancels, retries or resubmits
    anything.  The message carries what was last observed; ``notes`` say how to
    continue on the same job and are printed as ``note:`` lines.
    """

    def __init__(self, message: str, *, note: str) -> None:
        super().__init__(message)
        self.notes = (note,)


def timeout_error(command, *, timeout_s: float, waited_s: float, payload: dict | None) -> WaitTimeoutError:
    """The timeout of one wait, built from the last status it read (``None`` when it read none)."""
    target = command.target

    def ccb(name: str, *arguments: str) -> str:
        return _command_line(command, name, *arguments)

    quorum_argument = () if command.quorum is None else (str(command.quorum),)
    again = ccb(f'wait-{command.mode}', '--timeout', f'{timeout_s:g}', *quorum_argument, target)
    trace = ccb('trace', target)
    prefix = f'wait {command.mode} timed out for target {target} after {waited_s:.1f}s'
    if payload is None:
        return WaitTimeoutError(
            f'{prefix}: no status was read from ccbd during the wait',
            note=f'the job state is unknown and nothing was cancelled, retried or resubmitted; run `{trace}` or '
                 f'`{ccb("doctor")}`, then `{again}` to keep waiting on the same job; do not send the task again',
        )
    expected_count, replies, _terminal_count, _notice_count = latest_replies(payload)
    quorum = resolve_quorum(command, expected_count=expected_count)
    pending = _pending(payload)
    listed = ', '.join(f'{agent} job {job} ({state})' if job else f'{agent} ({state})' for agent, job, state in pending)
    received = f'{len(replies)} of {quorum} expected replies received'
    if any(state not in _ENDED_ATTEMPTS for _agent, _job, state in pending):
        return WaitTimeoutError(
            f'{prefix}: {received}; still pending: {listed}',
            note='the wait ended, not the task: nothing was cancelled, retried or resubmitted. Keep waiting on the '
                 f'same job with `{again}` (a larger --timeout waits longer; a running task may be waiting on its '
                 "provider's own retries); do not send the task again and do not stop or kill the project while "
                 'the task is in flight',
        )
    return WaitTimeoutError(
        f'{prefix}: {received}; no reply is pending: {listed}',
        note='nothing was cancelled, retried or resubmitted; the task ended without the reply this wait expects, '
             f'so inspect it with `{trace}` before sending anything again',
    )


def _pending(payload: dict) -> tuple[tuple[str, str, str], ...]:
    """The latest attempt of every route without a reply, each as ``(agent, job, attempt state)``."""
    answered = {str(reply.get('attempt_id') or '') for reply in payload.get('replies') or ()}
    pending = []
    for attempt in latest_attempt_map(payload.get('attempts') or ()).values():
        if str(attempt.get('attempt_id') or '') in answered:
            continue
        pending.append((str(attempt.get('agent_name') or ''), str(attempt.get('job_id') or ''),
                        str(attempt.get('attempt_state') or '')))
    return tuple(sorted(pending))


def _command_line(command, name: str, *arguments: str) -> str:
    """``ccb [--project P] <name> <arguments>`` as one shell-safe line.

    The selected project and every argument may be user-controlled, so each is quoted.
    """
    selected = ('--project', command.project) if command.project else ()
    return shlex.join(('ccb', *selected, name, *arguments))


__all__ = ['WaitTimeoutError', 'timeout_error']
