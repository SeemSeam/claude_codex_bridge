"""Opt-in Linux smoke of the keyboard-owned OMP worker: real OMP, real keys, real daemon, loopback model.

Run inside isolated PID, network and mount namespaces with a private ``/tmp`` tmpfs, exactly like
test/omp_worker_smoke.py (the rig refuses anything less and prints this command)::

    unshare --user --map-root-user --mount --pid --fork --net --mount-proc --propagation private sh -c 'mount -t tmpfs -o mode=1777,size=512m ccb-worker-fixture /tmp && exec env -i PATH="$PATH" CCB_FIXTURE_KEEP="${XDG_RUNTIME_DIR:-}" .venv/bin/python test/omp_worker_keyboard_smoke.py'
    # the same command with --beta auto runs the eager auto worker instead of the cold ondemand one;
    # --keep copies the project to $XDG_RUNTIME_DIR: the private /tmp ends with the namespace

Keys take the real path: tmux writes them to the worker pane's terminal, the worker owns the child's PTY,
and the native editor of an actual OMP child shows the result. Every model request is recorded and
classified by test/omp_fixture_classifier.py; the assertions are on the native editor's SHA-256, the
completion events, the session JSONL, the job and receipt state and the pane's visible frame, never on
request counts alone. Waits are on observed states; the only timed windows are the negative proofs.

Proven per run, for the ``beta`` worker: Enter, arrows, function keys and a terminal reply wake nothing; a
printable CJK character typed into a childless pane wakes it and is held as an unsent draft (backspace and
an early Enter included) until a deliberate Enter submits it; the reply is native and the worker then sleeps
by itself with an empty mailbox, keeps its last frame and leaves no child; Alt+Shift+W restores exactly that
session with no request; the same prompt typed twice is two turns, one through a tool continuation; a paste
split across the wake arrives once; an unsent draft, whitespace included, refuses the automatic and the
manual sleep; mailbox ask/reply, cancellation and a wrong checkpoint behave as in test/omp_worker_smoke.py;
a queued task never overwrites a draft and a local submission never joins a task's result; a replacement
daemon wakes the sleeping worker from the keyboard; a corrupted checkpoint refuses the keyboard too.
"""
from __future__ import annotations

import json
from pathlib import Path
import sys
import threading
import time
import uuid

from omp_fixture_classifier import anchor_of, without_reminders
from omp_worker_fixture import (CALLER, ESC_W, PASTE, PASTE_END, WORKER, Fixture, digest, isolated_run,
                                records)
from provider_backends.omp.worker import BANNER  # noqa: E402  # the worker's own line, read as the worker defines it

TERMINAL_REPLY = '1b5d35323b633b6332566a636d5607'  # an OSC 52 clipboard answer, as a terminal sends it unsolicited


def same(*pairs):
    """Assert each observed value equals the one it must have; a negative proof's whole body."""
    for value, want in pairs:
        assert value == want, (value, want)


class Keyboard(Fixture):
    """The keyboard smoke over the shared rig; ``WORKER`` is the pane a person types into."""

    script = Path(__file__)
    beta = 'ondemand'

    def __init__(self, root, loop):
        super().__init__(root, loop, modes={CALLER: 'legacy', WORKER: self.beta})

    # -- what every scenario asserts ----------------------------------------------------------------

    def published(self, n) -> bool:
        """The daemon published one live child of ``n`` whose own probe says the pane takes a keyboard."""
        return (self.state(n) == 'resident' and len(self.children(n)) == 1
                and self.probe(n).get('interactive') is True)

    def empty_and_idle(self, n) -> bool:
        return bool(self.sample(n)) and self.sample(n).get('idle') is True and self.draft(n) == digest('')

    def epoch(self, n) -> int:
        """The worker's keyboard generation, as its daemon reads it."""
        value = self.probe(n).get('input_epoch')
        assert type(value) is int, self.worker_status(n)
        return value

    def assert_turn(self, n, turn, text, epoch=None):
        """The model saw exactly what the editor held, as its own user turn, after the keyboard generation moved."""
        last = turn.primary.prompt
        assert last.role == 'user' and without_reminders(last.text) == text, turn.primary.evidence
        if epoch is not None:
            assert self.epoch(n) > epoch, 'the keyboard generation did not move with the keys'

    def finish_turn(self, n, turn, offset, jobs):
        """Let the held answer stream, then prove the turn where the user sees it and where it is recorded."""
        turn.release.set()
        self.wait('native reply visible', lambda: self.visible(n, turn.token), timeout=30)
        self.wait('turn settled', lambda: turn.state == 'done' and self.empty_and_idle(n), timeout=30)
        events = self.events_since(n, offset)
        settled = [row for row in events if row['type'] == 'agent_settled']
        assert len(settled) == 1 and turn.token in settled[0]['assistant']['text'], [row['type'] for row in events]
        assert not {'request_start', 'request_superseded', 'binding_error'} & {row['type'] for row in events}, \
            'a local prompt was taken for, or superseded, a dispatched request'
        assert turn.token in self.session_text(n, 'assistant')[-1], 'the reply is not in the native session'
        assert len(self.app.dispatcher._job_store.list_agent(n)) == jobs, 'a local prompt became a mailbox job'

    def assert_retained(self, n, live, turn):
        """A childless pane keeps the last native frame: nothing cleared, redrawn or replaced it."""
        sleeping = self.frame(n)
        assert sleeping == live, 'the pane did not keep the last native frame across the sleep'
        assert turn.token in '\n'.join(sleeping) and BANNER not in '\n'.join(sleeping)
        self.note_checkpoint(n, 'hibernated')
        assert int(self.tmux('display-message', '-p', '-t', self.panes[n], '#{pane_pid}')) == self.owners[n]
        time.sleep(.4)  # a negative proof: a sleeping pane draws nothing
        assert self.frame(n) == sleeping, 'a sleeping pane redrew'

    def note_checkpoint(self, n, phase):
        saved = self.checkpoint(n)
        assert saved['phase'] == phase and saved['checkpoint']['session_id'] == self.sessions[n], saved['phase']
        assert saved['previous'] not in self.seen, 'a hibernation record was reused'
        self.seen.add(saved['previous'])
        return saved

    def window(self, seconds, *pairs):
        """A negative proof held for a bounded window: every observed value keeps its required one."""
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            for observe, want in pairs:
                assert observe() == want, (observe(), want)
            time.sleep(.05)

    # -- the scenarios -------------------------------------------------------------------------------

    def cold_wake(self):
        n = WORKER
        resting = 'cold'
        if self.modes[n] != 'ondemand':  # the eager worker: it rested after the round its first task ran
            self.wait('eager worker resting', lambda: self.state(n) == 'hibernated' and not self.children(n), timeout=30)
            resting = 'hibernated'
            self.sessions[n] = self.checkpoint(n)['checkpoint']['session_id']
            self.seen.add(self.checkpoint(n)['previous'])
        else:
            assert not self.frame(n), 'a childless interactive pane draws nothing: no banner, no chrome'
        self.wait(f'{resting} worker observed', lambda: self.state(n) == resting and not self.children(n), timeout=15)
        self.set_idle(n, 30)
        requests = len(self.loop.history())
        assert self.modes[n] != 'ondemand' or not requests, 'a model request arrived before any key'
        for key in ('Enter', 'Up', 'F8'):  # an empty Enter, arrows and function keys wake nothing
            self.press(n, key)
        self.raw(n, TERMINAL_REPLY)
        self.window(.4, (lambda: self.state(n), resting), (lambda: self.children(n), set()),
                    (lambda: len(self.loop.history()), requests))
        draft = '你好 direct-one'
        turn = self.loop.expect(n, draft, kind='direct')
        self.type(n, '你')  # the first printable character: one wake, and nothing is sent anywhere yet
        self.wait('wake under way', lambda: self.worker_status(n).get('phase') == 'waking', timeout=10)
        self.type(n, '好 direct-oneX')
        self.press(n, 'BSpace')  # typeahead is edited as typed: the X never reaches the editor
        self.press(n, 'Enter')  # Enter before publication is never a submission
        self.wait('published with the unsent draft',
                  lambda: self.published(n) and self.draft(n) == digest(draft), timeout=40)
        assert len(self.loop.history()) == requests and turn.state == 'pending', 'a key before publication reached the model'
        assert self.visible(n, 'direct-one'), 'the unsent draft is not on the native screen'
        epoch, jobs = self.epoch(n), len(self.app.dispatcher._job_store.list_agent(n))
        offset = self.events[n].stat().st_size
        self.press(n, 'Enter')  # the deliberate Enter, after the handover
        self.wait('deliberate Enter reached the model', lambda: turn.state == 'open', timeout=15)
        self.assert_turn(n, turn, draft, epoch)
        self.finish_turn(n, turn, offset, jobs)
        self.sessions[n] = self.native(n)['session_id']  # the session the first wake opened
        assert self.session_text(n, 'user')[-1] == draft
        self.set_idle(n, 1.2)  # nothing was ever routed here: the worker still sleeps by itself once idle
        live = self.live_frame(n)
        self.wait('automatic sleep with no mailbox', lambda: self.state(n) == 'hibernated' and not self.children(n), timeout=20)
        self.assert_retained(n, live, turn)
        self.stage('cold CJK wake, unsent draft, deliberate Enter, native reply, automatic sleep, retained frame')

    def wake_only(self, *keys):
        n = WORKER
        requests, resting = len(self.loop.history()), self.frame(n)
        self.set_idle(n, 30)
        self.raw(n, *keys[:1])
        if keys[1:]:  # a split shortcut: ESC now, W in a later write, inside the worker's ESC expiry window (200 ms)
            time.sleep(.05)
            self.raw(n, *keys[1:])
        assert self.frame(n) == resting, 'a waking pane cleared or drew over its retained frame'
        self.wait('wake-only restore published', lambda: self.published(n) and self.draft(n) == digest(''), timeout=40)
        assert self.native(n)['session_id'] == self.sessions[n], 'another session was restored'
        assert len(self.loop.history()) == requests, 'a wake-only key reached the model'
        self.wait('restored editor at rest', lambda: self.empty_and_idle(n), timeout=15)
        self.stage(f'wake-only ({"+".join(keys)}) restored session {self.sessions[n][:8]} with no request')

    def repeated_prompt(self):
        n, text = WORKER, 'repeat this prompt'
        self.set_idle(n, 30)
        first = self.loop.expect(n, text, kind='direct', tool='first')
        second = self.loop.expect(n, text, kind='direct')
        self.arm_tool(n)
        for turn in (first, second):
            self.wait('editor empty and idle', lambda: self.empty_and_idle(n), timeout=20)
            epoch, jobs = self.epoch(n), len(self.app.dispatcher._job_store.list_agent(n))
            offset = self.events[n].stat().st_size
            self.type(n, text)  # live keys: forwarded to OMP's own editor byte for byte
            self.wait('typed text in the native editor', lambda: self.draft(n) == digest(text))
            assert turn.state == 'pending', 'typing alone reached the model'
            self.press(n, 'Enter')
            self.wait('prompt reached the model', lambda: turn.state == 'open', timeout=15)
            self.assert_turn(n, turn, text, epoch)
            turn.release.set()
            if any(step[0] == 'call' for step in turn.steps):
                self.wait('native tool running', lambda: (self.fx / n / 'held').exists(), timeout=30)
                child = self.child(n)
                row = self.manual('sleep', n)
                assert row['last_result'] == 'blocked' and row.get('reason'), row
                same((self.children(n), {str(child)}), (self.state(n), 'resident'))
                self.release_tool(n, 'first')
                self.wait('continuation answered', lambda: len(turn.requests) == 2, timeout=30)
            self.finish_turn(n, turn, offset, jobs)
        assert [item.kind for item in first.requests] == ['direct', 'continuation'] and not second.calls
        users, assistants = self.session_text(n, 'user'), self.session_text(n, 'assistant')
        assert users.count(text) == 2 and assistants[-2].count(first.token) == 1 and assistants[-1].count(second.token) == 1
        self.resize(n, 66, 28)  # narrow: the native screen keeps its reply
        assert self.visible(n, second.token) and not self.visible(n, BANNER)
        self.resize(n, 100, 30)  # wide again
        assert self.visible(n, second.token) and self.empty_and_idle(n)
        self.stage('identical prompts are two turns, one across a tool continuation; resize keeps the native screen')

    def pasted(self, n, accepted) -> str:
        """The text the native editor holds for a pasted draft, among the forms OMP's composer may keep it in."""
        return next(text for text in accepted if self.draft(n) == digest(text))

    def split_paste(self):
        n = WORKER
        row = self.manual('sleep', n)
        assert row['last_result'] == 'ok', row
        self.wait('asleep', lambda: self.state(n) == 'hibernated' and not self.children(n), timeout=20)
        self.note_checkpoint(n, 'hibernated')
        self.set_idle(n, 30)
        accepted = ('pasted line one\npasted line two', 'pasted line one pasted line two')
        turn = self.loop.expect(n, 'pasted line one', kind='direct')  # the first line names either form
        requests = len(self.loop.history())
        self.raw(n, PASTE)
        self.type(n, 'pasted line one')
        self.raw(n, '0d0a')  # the paste's own line end: content, never a submission
        self.wait('wake under way', lambda: self.worker_status(n).get('phase') == 'waking', timeout=10)
        self.wait('published with the paste still open', lambda: self.published(n), timeout=40)
        self.window(.4, (lambda: self.draft(n), digest('')))  # half a paste is never delivered
        self.type(n, 'pasted line two')
        self.raw(n, PASTE_END)
        self.wait('the whole paste in the editor once', lambda: self.draft(n) in {digest(text) for text in accepted},
                  timeout=15)
        assert turn.state == 'pending' and len(self.loop.history()) == requests, 'a paste reached the model'
        epoch, jobs = self.epoch(n), len(self.app.dispatcher._job_store.list_agent(n))
        offset = self.events[n].stat().st_size
        self.press(n, 'Enter')
        self.wait('pasted prompt reached the model', lambda: turn.state == 'open', timeout=15)
        self.assert_turn(n, turn, self.pasted(n, accepted), epoch)
        self.finish_turn(n, turn, offset, jobs)
        assert self.session_text(n, 'user')[-1] in accepted
        self.stage('a paste split across the wake arrived once, whole, and submitted only on Enter')

    def draft_refuses_sleep(self):
        n = WORKER
        self.set_idle(n, .6)
        self.wait('editor empty and idle', lambda: self.empty_and_idle(n), timeout=15)
        child = self.child(n)
        self.type(n, 'held draft')
        self.wait('unsent draft in the editor', lambda: self.draft(n) == digest('held draft'))
        self.window(2.5, (lambda: self.state(n), 'resident'), (lambda: self.children(n), {str(child)}),
                    (lambda: self.checkpoint(n), None))
        row = self.manual('sleep', n)
        assert row['last_result'] == 'blocked' and row.get('reason'), row
        same((self.children(n), {str(child)}), (self.draft(n), digest('held draft')))  # a refusal touches nothing
        for _ in range(len('held draft')):
            self.press(n, 'BSpace')
        self.wait('editor empty again', lambda: self.draft(n) == digest(''))
        self.type(n, ' ')  # whitespace alone is an unsent draft too
        self.wait('whitespace draft in the editor', lambda: self.draft(n) == digest(' '))
        row = self.manual('sleep', n)
        assert row['last_result'] == 'blocked' and row.get('reason'), row
        same((self.children(n), {str(child)}), (self.draft(n), digest(' ')))
        self.press(n, 'BSpace')
        self.wait('editor empty', lambda: self.draft(n) == digest(''))
        row = self.manual('sleep', n)
        assert row['last_result'] == 'ok', row
        self.wait('asleep once nothing is unsent', lambda: self.state(n) == 'hibernated' and not self.children(n), timeout=20)
        self.note_checkpoint(n, 'hibernated')
        self.stage('an unsent draft, whitespace included, refused the automatic and the manual sleep')

    def local_and_task(self):
        n, d = WORKER, self.app.dispatcher
        self.set_idle(n, 30)
        draft, token = 'local draft while a task waits', uuid.uuid4().hex
        local, task = self.loop.expect(n, draft, kind='direct'), self.loop.expect(n, token)
        self.type(n, draft)  # typed into the sleeping pane: the wake carries the draft
        self.wait('woken by the draft', lambda: self.published(n) and self.draft(n) == digest(draft), timeout=40)
        jobs, offset = len(d._job_store.list_agent(n)), self.events[n].stat().st_size
        self.ask(token)  # a mailbox task arrives while the draft is unsent
        self.window(1.5, (lambda: task.state, 'pending'), (lambda: self.draft(n), digest(draft)))
        job = d.latest_for_agent(n)
        assert job.request.body == token
        epoch = self.epoch(n)
        self.press(n, 'Enter')  # the local prompt is submitted while the task waits
        self.wait('local prompt reached the model', lambda: local.state == 'open', timeout=15)
        self.assert_turn(n, local, draft, epoch)
        self.window(1.0, (lambda: task.state, 'pending'))
        self.finish_turn(n, local, offset, jobs + 1)  # the queued task's own job is the only new one
        self.wait('task reached the model after the local turn', lambda: task.state == 'open', timeout=60)
        last = task.primary.prompt
        assert anchor_of(last.text) and token in last.text and draft not in last.text, 'the task carried the local prompt'
        task.release.set()
        self.wait('task completed', lambda: task.state == 'done' and d.get(job.job_id).status.value == 'completed', timeout=30)
        self.wait('caller resting', lambda: self.state(CALLER) == 'hibernated', timeout=30)
        receipt = self.receipts(job.job_id)
        assert len(receipt) == 1 and task.token in receipt[0]['content'] and local.token not in receipt[0]['content'], \
            "the task's receipt is not the task's own reply"
        users, assistants = self.session_text(n, 'user'), self.session_text(n, 'assistant')
        assert users[-2] == draft and token in users[-1] and draft not in users[-1]
        assert local.token in assistants[-2] and task.token in assistants[-1], 'local and mailbox replies changed places'
        self.set_idle(n, self.idle)
        self.sleep_proof([n])
        self.stage('a queued task waited for the draft; the local turn and the task kept their own replies')

    def cancel_with_draft(self):
        n, loop, d = WORKER, self.loop, self.app.dispatcher
        self.set_idle(n, 30)
        loop.cancelling, loop.disconnected = True, threading.Event()
        token, draft = uuid.uuid4().hex, 'typed while the task ran'
        task, local = loop.expect(n, token), loop.expect(n, draft, kind='direct')
        self.ask(token)
        self.wait('cancellable request', lambda: task.state == 'open', timeout=45)
        job = d.latest_for_agent(n)
        assert job.request.body == token and job.status.value == 'running'
        self.type(n, draft)
        self.wait('draft during the task', lambda: self.draft(n) == digest(draft))
        self.client.cancel(job.job_id)
        assert d.get(job.job_id).status.value == 'cancelled'
        self.wait('native stream cancelled', loop.disconnected.is_set, timeout=8)
        loop.cancelling = False
        self.wait('cancelled turn ended, draft kept', lambda: task.state == 'aborted' and self.sample(n).get('idle') is True
                  and self.draft(n) == digest(draft), timeout=15)
        jobs, offset = len(d._job_store.list_agent(n)), self.events[n].stat().st_size
        epoch = self.epoch(n)
        self.press(n, 'Enter')  # the kept draft is a local turn of its own
        self.wait('local prompt reached the model', lambda: local.state == 'open', timeout=15)
        self.assert_turn(n, local, draft, epoch)
        self.finish_turn(n, local, offset, jobs)
        assert d.get(job.job_id).status.value == 'cancelled', 'a cancelled task completed'
        self.wait('caller resting', lambda: self.state(CALLER) == 'hibernated', timeout=30)
        assert not self.receipts(job.job_id), 'a cancelled task left a receipt'
        self.set_idle(n, self.idle)
        self.sleep_proof([n])
        self.stage('cancellation ended only its mailbox turn; the draft submitted afterwards was a local turn')

    def receipts(self, job_id):
        """The caller's native receipt entries delivered for ``job_id``."""
        cp = json.loads(self.workers[CALLER].path.read_text())['checkpoint']
        return [e for e in records(cp['session_path'])
                if e.get('customType') == 'ccb-reply' and e.get('details', {}).get('delivery_id') == job_id]

    def keyboard_replacement(self):
        n = WORKER
        self.wait('resting', lambda: self.state(n) == 'hibernated' and not self.children(n), timeout=30)
        self.note_checkpoint(n, 'hibernated')
        draft, requests = 'typed under the replacement daemon', len(self.loop.history(n))
        turn = self.loop.expect(n, draft, kind='direct', hold=False)
        session = self.native(n)['session_id']
        self.replacement(token=turn.token, draft=draft, session=session)
        assert turn.state == 'done' and len(self.loop.history(n)) == requests + 1
        self.assert_turn(n, turn, draft)
        saved = self.checkpoint(n)
        assert saved['checkpoint']['session_id'] == session == self.sessions[n]
        self.stage('a replacement daemon woke the sleeping worker from the keyboard and restored the same session')

    def corrupted_checkpoint(self):
        n, loop = WORKER, self.loop
        self.wait('resting', lambda: self.state(n) == 'hibernated' and not self.children(n), timeout=30)
        original = self.workers[n].path.read_bytes()
        saved = json.loads(original)
        assert saved['checkpoint']['session_id'] == self.sessions[n]
        saved['checkpoint']['session_id'] = 'f' * 32
        self.workers[n].path.write_text(json.dumps(saved))
        requests = len(loop.history())
        for key in ('wake-only', 'printable'):  # both kinds of wake, each over the same corrupt record
            if key == 'wake-only':
                self.raw(n, *ESC_W)
            else:
                self.type(n, 'draft that must not leak')
            self.wait(f'{key} wake refused', lambda: self.state(n) == 'wake_blocked', timeout=15)
            assert not self.children(n) and len(loop.history()) == requests, 'a corrupt record was woken'
            record = self.checkpoint(n)
            assert record['checkpoint']['session_id'] == 'f' * 32, 'the daemon rewrote or adopted the corrupt record'
            self.wait('back at rest', lambda: self.state(n) == 'hibernated', timeout=10)
        self.workers[n].path.write_bytes(original)  # the record was the only thing wrong
        self.raw(n, *ESC_W)
        self.wait('restored after the repair', lambda: self.published(n) and self.draft(n) == digest(''), timeout=40)
        assert self.native(n)['session_id'] == self.sessions[n] and len(loop.history()) == requests, \
            'a failed wake leaked its draft into the restored session'
        self.stage('a corrupt checkpoint refused both keys; repaired, the same session restored with an empty editor')

    # -- orchestration -------------------------------------------------------------------------------

    def adopt_cycle(self, state):
        """The replacement daemon: adopt the resting workers, wake one from the keyboard, run a local turn, rest."""
        n = WORKER
        self.set_idle(n, 30)
        self.wait('sleeping worker adopted', lambda: self.state(n) == 'hibernated' and not self.children(n), timeout=30)
        time.sleep(.6)  # a negative proof: mounting a daemon never wakes a resting worker
        same((self.state(n), 'hibernated'), (self.children(n), set()))
        self.raw(n, *ESC_W)
        self.wait('woken from the keyboard by the replacement', lambda: self.published(n) and self.draft(n) == digest(''),
                  timeout=40)
        assert self.native(n)['session_id'] == state['session'], 'the replacement restored another session'
        self.type(n, state['draft'])
        self.press(n, 'Enter')
        self.wait('local reply visible', lambda: self.visible(n, state['token']), timeout=45)
        self.wait('turn settled', lambda: self.empty_and_idle(n), timeout=30)
        self.set_idle(n, self.idle)
        self.wait('asleep again', lambda: self.state(n) == 'hibernated' and not self.children(n), timeout=30)
        assert self.checkpoint(n)['checkpoint']['session_id'] == state['session']

    def run(self):
        self.environment()
        self.write_config()
        try:
            self.mount()
            if self.modes[WORKER] != 'ondemand':  # an eager worker holds no durable history until its first task
                self.mailbox_round(1)
            self.cold_wake()
            self.wake_only('1b', '57')  # the wake shortcut in two reads
            self.repeated_prompt()
            self.split_paste()
            self.draft_refuses_sleep()
            self.mailbox_round(1)
            self.local_and_task()
            self.cancel_with_draft()
            self.keyboard_replacement()
            self.corrupted_checkpoint()
            self.wrong_session()
            self.loop.settle()
            print('keyboard smoke passed: model requests', self.loop.counts(), 'turns',
                  [(turn.kind, turn.state) for turn in self.loop.turns], 'instances', len(self.seen), flush=True)
        finally:
            self.unmount()
            self.cleanup()


if __name__ == '__main__':
    argv = sys.argv[1:]
    for index, argument in enumerate(argv):
        if argument == '--beta':
            Keyboard.beta, argv = argv[index + 1], argv[:index] + argv[index + 2:]
            break
    isolated_run(Keyboard, argv)
