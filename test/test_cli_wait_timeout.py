from __future__ import annotations

import re
import shlex

import pytest

from cli.models import ParsedWaitCommand
from cli.services.wait_runtime.timeout import WaitTimeoutError, timeout_error
from message_bureau.control_queue_runtime.ack import TERMINAL_ATTEMPT_STATES
from message_bureau.model_enums import AttemptState

# Every attempt state the message bureau does not count as terminal may still produce its reply.
_OPEN_ATTEMPTS = sorted(state.value for state in AttemptState if state not in TERMINAL_ATTEMPT_STATES)
_ENDED_ATTEMPTS = sorted(state.value for state in TERMINAL_ATTEMPT_STATES)


def _routes(*agents: tuple[str, str, str, str], status: str = 'running') -> dict:
    """A message with one latest attempt and one job in ``status`` per ``(agent, job, attempt, state)``."""
    return {
        'resolved_kind': 'message',
        'attempts': [
            {'attempt_id': attempt, 'message_id': 'msg_1', 'agent_name': agent, 'job_id': job, 'retry_index': 0,
             'attempt_state': state, 'updated_at': '2026-12-17T00:00:00Z'}
            for agent, job, attempt, state in agents
        ],
        'replies': [],
        'jobs': [{'job_id': job, 'agent_name': agent, 'status': status} for agent, job, _a, _s in agents],
    }


def _timeout(payload: dict | None, **command_fields) -> WaitTimeoutError:
    fields = {'project': None, 'mode': 'all', 'target': 'job_1', 'timeout_s': 90.0} | command_fields
    command = ParsedWaitCommand(**fields)
    return timeout_error(command, timeout_s=90.0, waited_s=90.0, payload=payload)


def _commands(notes: tuple[str, ...]) -> list[list[str]]:
    """Every shell command the notes name, split the way a shell would run it."""
    return [shlex.split(line) for note in notes for line in re.findall(r'`([^`]+)`', note)]


def test_open_and_ended_attempt_states_partition_the_authoritative_set() -> None:
    assert _OPEN_ATTEMPTS == ['delivering', 'pending', 'reply_ready', 'running', 'runtime_dead', 'stalled',
                              'waiting_completion']
    assert _ENDED_ATTEMPTS == ['cancelled', 'completed', 'dead_letter', 'failed', 'incomplete', 'superseded']


def test_timeout_lists_the_routes_still_pending_and_the_command_that_keeps_waiting() -> None:
    two = _routes(('claude', 'job_1', 'att_1', 'running'), ('codex', 'job_2', 'att_2', 'running'))
    two['replies'] = [{'reply_id': 'rep_1', 'attempt_id': 'att_1', 'terminal_status': 'completed'}]

    error = _timeout(two, mode='quorum', quorum=2, target='msg_1')

    assert str(error) == ('wait quorum timed out for target msg_1 after 90.0s: 1 of 2 expected replies received; '
                          'still pending: codex job job_2 (running)')
    (note,) = error.notes
    assert note.startswith('the wait ended, not the task: nothing was cancelled, retried or resubmitted')
    assert '`ccb wait-quorum --timeout 90 2 msg_1`' in note and 'do not send the task again' in note


@pytest.mark.parametrize('state', _OPEN_ATTEMPTS)
def test_timeout_trusts_an_open_attempt_over_a_finished_job(state: str) -> None:
    """A job that already reads ``failed`` masks nothing: an open attempt may still produce its reply."""
    route = _routes(('claude', 'job_1', 'att_1', state), status='failed')

    error = _timeout(route)

    assert str(error) == (f'wait all timed out for target job_1 after 90.0s: 0 of 1 expected replies received; '
                          f'still pending: claude job job_1 ({state})')
    (note,) = error.notes
    assert 'Keep waiting on the same job with `ccb wait-all --timeout 90 job_1`' in note


@pytest.mark.parametrize('state', _ENDED_ATTEMPTS)
def test_timeout_on_an_ended_attempt_points_to_trace_and_never_to_waiting(state: str) -> None:
    """Only an authoritative terminal attempt state ends a route without a reply, whatever its job says."""
    route = _routes(('claude', 'job_1', 'att_1', state))  # its job still reads running

    error = _timeout(route)

    assert str(error) == (f'wait all timed out for target job_1 after 90.0s: 0 of 1 expected replies received; '
                          f'no reply is pending: claude job job_1 ({state})')
    (note,) = error.notes
    assert 'ended without the reply this wait expects' in note and '`ccb trace job_1`' in note
    assert 'Keep waiting' not in note


def test_timeout_without_a_status_read_says_the_state_is_unknown() -> None:
    error = _timeout(None)

    assert str(error) == 'wait all timed out for target job_1 after 90.0s: no status was read from ccbd during the wait'
    (note,) = error.notes
    assert 'the job state is unknown' in note and 'do not send the task again' in note
    assert _commands(error.notes) == [['ccb', 'trace', 'job_1'], ['ccb', 'doctor'],
                                      ['ccb', 'wait-all', '--timeout', '90', 'job_1']]


def test_recovery_commands_keep_the_selected_project_and_quote_user_input() -> None:
    """Every command in the guidance runs on the selected project; the project and the target are quoted."""
    project, target = '/data/proj a;b', "job 1;$(touch pwned)'"
    selected = ['--project', project]
    running = _routes(('claude', 'job_1', 'att_1', 'running'), ('codex', 'job_2', 'att_2', 'running'))
    ended = _routes(('claude', 'job_1', 'att_1', 'failed'), ('codex', 'job_2', 'att_2', 'cancelled'))
    fields = dict(mode='quorum', target=target, project=project, quorum=2)

    assert _commands(_timeout(running, **fields).notes) == [
        ['ccb', *selected, 'wait-quorum', '--timeout', '90', '2', target]]
    assert _commands(_timeout(ended, **fields).notes) == [['ccb', *selected, 'trace', target]]
    assert _commands(_timeout(None, **fields).notes) == [
        ['ccb', *selected, 'trace', target], ['ccb', *selected, 'doctor'],
        ['ccb', *selected, 'wait-quorum', '--timeout', '90', '2', target]]


def test_a_target_that_needs_no_quoting_is_written_as_typed() -> None:
    error = _timeout(_routes(('claude', 'job_1', 'att_1', 'running')), project='/data/proj')

    (note,) = error.notes
    assert '`ccb --project /data/proj wait-all --timeout 90 job_1`' in note
