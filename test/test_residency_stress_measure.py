"""The residency stress benchmark's own bookkeeping, checked without a process, a socket or a model.

test/residency_stress.py is opt-in and needs an isolated namespace, so a wrong count or an invented timing would pass
there unnoticed: which task is followed by the worker's rest, that one task is one job however many rows CCBD
appended for it, that a receipt is the caller's reply delivery of the task's own reply record, and that every figure
of the summary comes only from the tasks that measured it.
"""
from __future__ import annotations

import os
import sys
from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import residency_stress as stress  # noqa: E402


def task(index, woke, **marks):
    """A finished mailbox task carrying only the marks it measured; every one peaks at 4000 KiB."""
    return dict(index=index, woke=woke, missed=marks.pop('missed', False), peak=(4000, 0), **marks)


@pytest.mark.parametrize('cycles, followed', [(1, [False]), (2, [True, False]), (3, [True, False, False]), (4, [True, False, True, False])])
def test_only_the_task_before_a_planned_warm_one_leaves_the_rest_unawaited(cycles, followed):
    assert [stress.paired(index, cycles) for index in range(cycles)] == followed


def test_one_task_is_one_job_however_many_rows_ccbd_appended():
    rows = [SimpleNamespace(job_id=job, request=SimpleNamespace(body=body)) for job, body in
            [('job-1', 'token'), ('job-1', 'token'), ('job-1', 'token'), ('job-0', 'earlier')]]  # accepted, running, completed
    assert stress.task_job(rows, 'token') == {'job-1'}
    assert stress.task_job(rows, 'never-asked') == set()


def test_receipt_is_the_callers_reply_delivery_of_the_tasks_own_reply_record():
    mailbox = object.__new__(stress.Mailbox)
    attempt = SimpleNamespace(attempt_id='attempt-1', message_id='message-1')
    superseded = SimpleNamespace(reply_id='reply-0', attempt_id='attempt-0')  # an earlier attempt of the same message
    reply = SimpleNamespace(reply_id='reply-1', attempt_id='attempt-1')

    def delivery(job, reply_id):  # CCBD appended the delivery's acceptance and later its completion
        record = SimpleNamespace(job_id=job, request=SimpleNamespace(message_type='reply_delivery'),
                                 provider_options={'reply_delivery_reply_id': reply_id})
        return [record, record]

    statuses = {'receipt-0': 'completed', 'receipt-1': 'completed'}
    caller_rows = delivery('receipt-0', 'reply-0') + delivery('receipt-1', 'reply-1')
    mailbox.caller = 'alpha'
    mailbox.app = SimpleNamespace(dispatcher=SimpleNamespace(
        _message_bureau_control=SimpleNamespace(
            _attempt_store=SimpleNamespace(get_latest_by_job_id=lambda job: attempt if job == 'job-1' else None),
            _reply_store=SimpleNamespace(list_message=lambda message: [superseded, reply] if message == 'message-1' else [])),
        _job_store=SimpleNamespace(list_agent=lambda agent: caller_rows if agent == 'alpha' else []),
        get=lambda job: SimpleNamespace(status=SimpleNamespace(value=statuses[job]))))
    assert mailbox.receipts('job-1') == ([reply], {'receipt-1'})
    assert mailbox.received('job-1')
    assert mailbox.receipts('job-without-attempt') == ([], set()) and not mailbox.received('job-without-attempt')
    statuses['receipt-1'] = 'running'
    assert not mailbox.received('job-1')  # delivered, not yet completed
    caller_rows = delivery('receipt-1', 'reply-1') + delivery('receipt-2', 'reply-1')
    with pytest.raises(AssertionError, match='2 receipts'):
        mailbox.received('job-1')  # a second receipt for one reply is a fault, never a second sample


def test_summary_counts_a_missed_warm_sample_as_cold_and_times_only_what_was_observed():
    cold = [('wake', .1, True), ('sleep', .2, True)]
    rows = [
        task(0, True, accepted=.01, verified=.05, model=.06, settled=.2, receipt=2.5, idle=(3000, 0)),  # the next task reuses its instance
        task(1, True, missed=True, accepted=.01, model=.06, settled=.2, receipt=2.5, idle=(3000, 0), rest=8.2, residual=(400, 0),
             hibernate=8.),  # meant to find the worker resident, but it had idled out
        task(2, True, accepted=.01, verified=.05, model=.06, settled=.2, receipt=2.5, rest=8.2, residual=(400, 0), hibernate=8.),
    ]  # the unpaired final cold task
    measured = stress.measure(rows, cold * 3)
    assert (measured['tasks'], measured['cold_tasks'], measured['warm_tasks'], measured['warm_missed']) == (3, 3, 0, 1)
    assert measured['verified_missed'] == 1 and measured['cold_ms']['verified']['n'] == 2
    assert measured['cold_ms']['rest']['n'] == measured['hibernate_ms']['n'] == 2
    assert measured['warm_ms']['verified'] == dict(n=0)
    assert measured['pss_kib']['resident']['n'] == 2 and measured['pss_kib']['residual']['n'] == 2
    assert measured['daemon_wakes'] == measured['daemon_sleeps'] == 3


def test_summary_of_a_pair_takes_the_rest_from_the_warm_task():
    rows = [task(0, True, accepted=.01, verified=.9, model=1., settled=1.2, receipt=3.7, idle=(3000, 0)),
            task(1, False, accepted=.01, verified=.02, model=.05, settled=.2, receipt=2.7, idle=(3000, 0), rest=7.3, residual=(400, 0),
                 hibernate=7.1)]
    measured = stress.measure(rows, [('wake', .1, True), ('sleep', .2, True)])
    assert (measured['cold_tasks'], measured['warm_tasks'], measured['warm_missed'], measured['verified_missed']) == (1, 1, 0, 0)
    assert measured['cold_ms']['rest'] == dict(n=0)
    assert measured['hibernate_ms'] == dict(n=1, p50=7100., p95=7100., max=7100.)
    assert measured['warm_ms']['verified']['n'] == 1 and measured['reduction_pct'] == 90.


def test_native_pids_below_a_pane_are_integers_like_the_daemons_verified_identity(monkeypatch):
    monkeypatch.setattr(stress, 'natives', lambda pid: {'387': 100061565})
    assert stress.natives_below(1) == {387: 100061565}
