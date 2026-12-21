from __future__ import annotations

import io
from pathlib import Path
from types import SimpleNamespace

import pytest

from cli.context import CliContextBuilder
from cli.models import ParsedWaitCommand
from cli.phase2_errors import handle_phase2_exception
from cli.services.wait import WaitTimeoutError, wait_for_replies
from cli.services.wait_runtime.service import wait_for_replies as _wait_with_clock


def _build_context(project_root: Path) -> object:
    (project_root / '.ccb').mkdir(parents=True, exist_ok=True)
    (project_root / '.ccb' / 'ccb.config').write_text('demo:codex\n', encoding='utf-8')
    command = ParsedWaitCommand(project=None, mode='any', target='msg_1')
    return CliContextBuilder().build(command, cwd=project_root, bootstrap_if_missing=False)


def test_wait_for_replies_any_polls_until_reply_arrives(tmp_path: Path, monkeypatch) -> None:
    project_root = tmp_path / 'repo-wait-any'
    project_root.mkdir()
    context = _build_context(project_root)
    command = ParsedWaitCommand(project=None, mode='any', target='msg_1', timeout_s=1.0)

    payloads = [
        {
            'resolved_kind': 'message',
            'attempts': [
                {
                    'attempt_id': 'att_1',
                    'message_id': 'msg_1',
                    'agent_name': 'codex',
                    'retry_index': 0,
                    'updated_at': '2026-03-30T00:00:01Z',
                }
            ],
            'replies': [],
        },
        {
            'resolved_kind': 'message',
            'attempts': [
                {
                    'attempt_id': 'att_1',
                    'message_id': 'msg_1',
                    'agent_name': 'codex',
                    'retry_index': 0,
                    'updated_at': '2026-03-30T00:00:02Z',
                }
            ],
            'replies': [
                {
                    'reply_id': 'rep_1',
                    'message_id': 'msg_1',
                    'attempt_id': 'att_1',
                    'agent_name': 'codex',
                    'terminal_status': 'completed',
                    'reason': 'task_complete',
                    'finished_at': '2026-03-30T00:00:10Z',
                    'reply': 'done',
                }
            ],
        },
    ]

    class _FakeClient:
        def trace(self, target: str) -> dict:
            assert target == 'msg_1'
            return payloads.pop(0)

    seen: list[bool] = []

    def _connect(context, allow_restart_stale):
        seen.append(allow_restart_stale)
        return SimpleNamespace(client=_FakeClient())

    monkeypatch.setattr(
        'cli.services.wait.connect_mounted_daemon',
        _connect,
    )
    monkeypatch.setattr('cli.services.wait.time.sleep', lambda value: None)

    summary = wait_for_replies(context, command)

    assert summary.mode == 'any'
    assert summary.target == 'msg_1'
    assert summary.resolved_kind == 'message'
    assert summary.expected_count == 1
    assert summary.received_count == 1
    assert summary.terminal_count == 1
    assert summary.notice_count == 0
    assert summary.wait_status == 'satisfied'
    assert summary.replies[0]['reply_id'] == 'rep_1'
    assert summary.replies[0]['reply'] == 'done'
    assert seen == [False]


def test_wait_for_replies_quorum_uses_latest_attempt_per_agent(tmp_path: Path, monkeypatch) -> None:
    project_root = tmp_path / 'repo-wait-quorum'
    project_root.mkdir()
    context = _build_context(project_root)
    command = ParsedWaitCommand(project=None, mode='quorum', target='msg_1', quorum=1, timeout_s=1.0)

    payload = {
        'resolved_kind': 'message',
        'attempts': [
            {
                'attempt_id': 'att_old',
                'message_id': 'msg_1',
                'agent_name': 'codex',
                'retry_index': 0,
                'updated_at': '2026-03-30T00:00:02Z',
            },
            {
                'attempt_id': 'att_new',
                'message_id': 'msg_1',
                'agent_name': 'codex',
                'retry_index': 1,
                'updated_at': '2026-03-30T00:00:03Z',
            },
        ],
        'replies': [
            {
                'reply_id': 'rep_old',
                'message_id': 'msg_1',
                'attempt_id': 'att_old',
                'agent_name': 'codex',
                'terminal_status': 'incomplete',
                'reason': 'need_retry',
                'finished_at': '2026-03-30T00:00:04Z',
                'reply': 'retry me',
            },
            {
                'reply_id': 'rep_new',
                'message_id': 'msg_1',
                'attempt_id': 'att_new',
                'agent_name': 'codex',
                'terminal_status': 'completed',
                'reason': 'task_complete',
                'finished_at': '2026-03-30T00:00:05Z',
                'reply': 'final answer',
            },
        ],
    }

    class _FakeClient:
        def trace(self, target: str) -> dict:
            assert target == 'msg_1'
            return payload

    seen: list[bool] = []

    def _connect(context, allow_restart_stale):
        seen.append(allow_restart_stale)
        return SimpleNamespace(client=_FakeClient())

    monkeypatch.setattr(
        'cli.services.wait.connect_mounted_daemon',
        _connect,
    )

    summary = wait_for_replies(context, command)

    assert summary.mode == 'quorum'
    assert summary.expected_count == 1
    assert summary.received_count == 1
    assert summary.terminal_count == 1
    assert summary.notice_count == 0
    assert summary.wait_status == 'satisfied'
    assert summary.replies[0]['reply_id'] == 'rep_new'
    assert summary.replies[0]['reply'] == 'final answer'
    assert seen == [False]


def test_wait_for_replies_returns_notice_when_heartbeat_arrives_first(tmp_path: Path, monkeypatch) -> None:
    project_root = tmp_path / 'repo-wait-heartbeat'
    project_root.mkdir()
    context = _build_context(project_root)
    command = ParsedWaitCommand(project=None, mode='any', target='msg_1', timeout_s=1.0)

    payload = {
        'resolved_kind': 'message',
        'attempts': [
            {
                'attempt_id': 'att_1',
                'message_id': 'msg_1',
                'agent_name': 'codex',
                'job_id': 'job_1',
                'retry_index': 0,
                'updated_at': '2026-03-30T00:10:00Z',
            }
        ],
        'replies': [
            {
                'reply_id': 'rep_heartbeat',
                'message_id': 'msg_1',
                'attempt_id': 'att_1',
                'agent_name': 'codex',
                'terminal_status': 'incomplete',
                'notice': True,
                'notice_kind': 'heartbeat',
                'last_progress_at': '2026-03-30T00:00:00Z',
                'heartbeat_silence_seconds': 600.0,
                'reason': None,
                'finished_at': '2026-03-30T00:10:00Z',
                'reply': 'task still running',
            }
        ],
    }

    class _FakeClient:
        def trace(self, target: str) -> dict:
            assert target == 'msg_1'
            return payload

    seen: list[bool] = []

    def _connect(context, allow_restart_stale):
        seen.append(allow_restart_stale)
        return SimpleNamespace(client=_FakeClient())

    monkeypatch.setattr(
        'cli.services.wait.connect_mounted_daemon',
        _connect,
    )

    summary = wait_for_replies(context, command)

    assert summary.wait_status == 'notice'
    assert summary.received_count == 1
    assert summary.terminal_count == 0
    assert summary.notice_count == 1
    assert summary.replies[0]['notice'] is True
    assert summary.replies[0]['notice_kind'] == 'heartbeat'
    assert summary.replies[0]['job_id'] == 'job_1'
    assert seen == [False]


# -- bounded timeout ---------------------------------------------------------


class _ClientError(Exception):
    pass


class _ServiceError(Exception):
    pass


class _Clock:
    """A clock that only a connection, a status read or a sleep moves."""

    def __init__(self, *, read_s: float = 0.0, connect_s: float = 0.0) -> None:
        self.now = 1000.0
        self.read_s, self.connect_s = read_s, connect_s
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


class _Daemon:
    """A mounted daemon whose ``trace`` answer follows a time script.

    ``script`` is ``[(seconds since start, payload or exception), ...]``: a read returns, or raises,
    the latest entry at or before the moment it ends.  Every call is recorded.
    """

    def __init__(self, clock: _Clock, script: list[tuple[float, object]]) -> None:
        self.clock, self.script = clock, sorted(script, key=lambda item: item[0])
        self.started = clock.now
        self.calls: list[tuple[str, str]] = []
        self.connects: list[bool] = []

    def connect(self, context, allow_restart_stale: bool):
        self.connects.append(allow_restart_stale)
        self.clock.now += self.clock.connect_s
        return SimpleNamespace(client=self)

    def trace(self, target: str) -> dict:
        self.calls.append(('trace', target))
        self.clock.now += self.clock.read_s
        elapsed = self.clock.now - self.started
        outcome = self.script[0][1]
        for at, candidate in self.script:
            if at <= elapsed:
                outcome = candidate
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    def cancel(self, target: str) -> dict:
        self.calls.append(('cancel', target))
        return {}

    retry = resubmit = cancel


def _wait(daemon: _Daemon, clock: _Clock, context, command):
    return _wait_with_clock(
        context,
        command,
        connect_mounted_daemon_fn=daemon.connect,
        client_error_cls=_ClientError,
        service_error_cls=_ServiceError,
        monotonic_fn=clock.monotonic,
        sleep_fn=clock.sleep,
    )


def _routes(*agents: tuple[str, str, str, str]) -> dict:
    """A message with one latest attempt and one running job per ``(agent, job, attempt, state)``."""
    return {
        'resolved_kind': 'message',
        'attempts': [
            {'attempt_id': attempt, 'message_id': 'msg_1', 'agent_name': agent, 'job_id': job, 'retry_index': 0,
             'attempt_state': state, 'updated_at': '2026-12-17T00:00:00Z'}
            for agent, job, attempt, state in agents
        ],
        'replies': [],
        'jobs': [{'job_id': job, 'agent_name': agent, 'status': 'running'} for agent, job, _attempt, _state in agents],
    }


def _answered(payload: dict, attempt: str = 'att_1', *, reply_id: str = 'rep_1', text: str = 'the late answer') -> dict:
    return dict(payload, replies=[
        {'reply_id': reply_id, 'message_id': 'msg_1', 'attempt_id': attempt, 'agent_name': 'claude',
         'terminal_status': 'completed', 'reason': 'task_complete', 'finished_at': '2026-12-17T00:01:32Z', 'reply': text},
    ])


def test_wait_timeout_ends_only_the_wait_and_a_later_wait_takes_the_late_reply(tmp_path: Path, monkeypatch) -> None:
    """The observed run: transient provider errors delayed the answer to 92 s and ``--timeout 90`` expired."""
    monkeypatch.setenv('CCB_WAIT_POLL_INTERVAL_S', '1')
    clock = _Clock()
    running = _routes(('claude', 'job_1', 'att_1', 'running'))
    daemon = _Daemon(clock, [(0, running), (92, _answered(running))])
    context = _build_context(tmp_path / 'repo-wait-timeout')
    command = ParsedWaitCommand(project=None, mode='all', target='job_1', timeout_s=90.0)

    with pytest.raises(WaitTimeoutError) as caught:
        _wait(daemon, clock, context, command)
    error = caught.value
    assert isinstance(error, RuntimeError)  # the failure envelope and exit code are unchanged
    assert str(error) == ('wait all timed out for target job_1 after 90.0s: 0 of 1 expected replies received; '
                          'still pending: claude job job_1 (running)')
    (note,) = error.notes
    assert 'the wait ended, not the task: nothing was cancelled, retried or resubmitted' in note
    assert '`ccb wait-all --timeout 90 job_1`' in note
    assert 'do not send the task again' in note and 'do not stop or kill the project' in note
    # The explicit timeout is the whole wait: its polls stop exactly at the deadline.
    assert clock.now - daemon.started == 90.0 and set(clock.sleeps) == {1.0}
    assert len(daemon.calls) == 91

    summary = _wait(daemon, clock, context, command)

    assert summary.wait_status == 'satisfied' and summary.received_count == 1
    assert summary.replies[0]['reply_id'] == 'rep_1' and summary.replies[0]['reply'] == 'the late answer'
    assert summary.replies[0]['job_id'] == 'job_1' and summary.waited_s == 2.0
    # Before and after the timeout the job was only read: nothing was cancelled, retried or resubmitted.
    assert set(daemon.calls) == {('trace', 'job_1')} and len(daemon.calls) == 91 + 3

    err = io.StringIO()
    assert handle_phase2_exception(err, command_kind='wait-all', exc=error) == 1
    assert err.getvalue().splitlines() == ['command_status: failed', f'error: {error}', f'note: {note}']


def test_wait_deadline_covers_slow_reads_and_reconnects(tmp_path: Path, monkeypatch) -> None:
    """Reconnects and slow status reads never restart the clock of an explicit timeout."""
    monkeypatch.setenv('CCB_WAIT_POLL_INTERVAL_S', '5')
    clock = _Clock(read_s=7.0)
    daemon = _Daemon(clock, [(0, _ClientError('ccbd closed the connection'))])
    context = _build_context(tmp_path / 'repo-wait-unreachable')
    command = ParsedWaitCommand(project=None, mode='any', target='job_1', timeout_s=20.0)

    with pytest.raises(WaitTimeoutError) as caught:
        _wait(daemon, clock, context, command)

    # Reads end at 7 s and 19 s inside the deadline; the pause after the second one reaches it,
    # so no third read starts.
    assert clock.now - daemon.started == 20.0
    assert clock.sleeps == [5.0, 1.0]
    assert daemon.connects == [False, False, False] and len(daemon.calls) == 2
    assert str(caught.value) == 'wait any timed out for target job_1 after 20.0s: no status was read from ccbd during the wait'
    (note,) = caught.value.notes
    assert 'the job state is unknown' in note and '`ccb trace job_1`' in note
    assert '`ccb wait-any --timeout 20 job_1`' in note and 'do not send the task again' in note


@pytest.mark.parametrize('read_s, connect_s, waited_s, sleeps', [
    (9.0, 4.0, 20.0, [3.0]),  # the pause after the reconnect uses up the time that is left
    (5.0, 12.0, 29.0, [0.0]),  # the reconnect itself crosses the deadline
])
def test_wait_starts_no_read_once_a_reconnect_or_its_pause_reaches_the_deadline(
    tmp_path: Path, monkeypatch, read_s: float, connect_s: float, waited_s: float, sleeps: list[float],
) -> None:
    monkeypatch.setenv('CCB_WAIT_POLL_INTERVAL_S', '5')
    clock = _Clock(read_s=read_s, connect_s=connect_s)
    daemon = _Daemon(clock, [(0, _ClientError('ccbd closed the connection'))])
    context = _build_context(tmp_path / 'repo-wait-reconnect')
    command = ParsedWaitCommand(project=None, mode='any', target='job_1', timeout_s=20.0)

    with pytest.raises(WaitTimeoutError) as caught:
        _wait(daemon, clock, context, command)

    assert clock.now - daemon.started == waited_s and clock.sleeps == sleeps
    assert len(daemon.calls) == 1 and daemon.connects == [False, False]
    assert str(caught.value).startswith(f'wait any timed out for target job_1 after {waited_s:.1f}s: no status was read')


def test_wait_whose_first_connection_outlives_the_timeout_reads_nothing(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv('CCB_WAIT_POLL_INTERVAL_S', '5')
    clock = _Clock(connect_s=25.0)
    daemon = _Daemon(clock, [(0, _routes(('claude', 'job_1', 'att_1', 'running')))])
    context = _build_context(tmp_path / 'repo-wait-slow-connect')
    command = ParsedWaitCommand(project=None, mode='all', target='job_1', timeout_s=20.0)

    with pytest.raises(WaitTimeoutError) as caught:
        _wait(daemon, clock, context, command)

    assert daemon.calls == [] and daemon.connects == [False] and clock.sleeps == []
    assert str(caught.value) == ('wait all timed out for target job_1 after 25.0s: no status was read from ccbd '
                                 'during the wait')


def test_wait_timeout_keeps_waiting_on_the_routes_still_running(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv('CCB_WAIT_TIMEOUT_S', raising=False)
    monkeypatch.setenv('CCB_WAIT_POLL_INTERVAL_S', '10')
    clock = _Clock()
    two = _routes(('claude', 'job_1', 'att_1', 'running'), ('codex', 'job_2', 'att_2', 'running'))
    daemon = _Daemon(clock, [(0, _answered(two))])
    context = _build_context(tmp_path / 'repo-wait-quorum-late')
    command = ParsedWaitCommand(project=None, mode='quorum', target='msg_1', quorum=2)  # the default 30 s timeout

    with pytest.raises(WaitTimeoutError) as caught:
        _wait(daemon, clock, context, command)

    assert str(caught.value) == ('wait quorum timed out for target msg_1 after 30.0s: 1 of 2 expected replies received; '
                                 'still pending: codex job job_2 (running)')
    (note,) = caught.value.notes
    assert '`ccb wait-quorum --timeout 30 2 msg_1`' in note
    assert clock.sleeps == [10.0, 10.0, 10.0]

