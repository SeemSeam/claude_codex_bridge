"""Keyboard and mailbox scenarios of the real-project smoke; test/omp_project_smoke.py runs them.

``keyboard(p)`` and ``mailbox(p)`` take the driver's ``Project``: a unique external project that the real
``ccb_test`` start launched under an isolated HOME, with two OMP agents (``alpha`` the caller, ``beta`` the
asked worker, ``ondemand`` or explicit ``auto``), real tmux panes, a real CCBD daemon and, as its only
model, the loopback provider and ledger of test/omp_fixture_classifier.py.

Nothing here mounts a daemon, tags a pane, rewrites a record or asks a worker directly. Keys take the
real path (tmux writes them to the project's own pane, the worker owns the child's PTY, the native
editor of the actual OMP child shows the result). A manual sleep or wake is the memory panel's own
request; tasks are the real ask CLI, ``ask beta from alpha``, and jobs are what the CLI's ``pend``,
``cancel`` and ``queue`` read. Every assertion is on what a person or an operator can observe: the
residency panel row, the pane's frame, the process table (worker pid and kernel birth, the native child
present or gone), the native editor's SHA-256, the session JSONL, the completion events and the
classified model ledger. Waits are on observed states; the only timed windows are negative proofs.
The daemon judges an idle worker no oftener than its residency pass, so every automatic sleep is waited
for in that rhythm (``PASS_S``).

Proven per run of ``keyboard(p)``: Enter, arrows, function keys and a terminal reply wake nothing; a
printable CJK character typed into a childless pane wakes it and is held as an unsent draft (backspace
and an early Enter included) until a deliberate Enter submits it; the reply is native, the turn leaves no
mailbox, and the worker then sleeps by itself with an empty mailbox, keeps its last frame and leaves no
child; Alt+Shift+W, in two writes, restores exactly that session with no request; the same prompt typed
twice is two turns, one across a tool continuation, and a turn running a tool refuses the sleep; a paste
split across a wake arrives once, whole; an unsent draft, whitespace included, refuses the automatic and
the manual sleep; a queued task never overwrites a draft and a local submission never joins a task's
result; cancelling the task keeps the typed draft for a local turn of its own and leaves no receipt.

Proven per run of ``mailbox(p)``: a task wakes a resting worker for one native request and leaves it
hibernated again, its child gone and its worker the same process; the next task resumes the original
session with the earlier task still in the model context; concurrent asks run one at a time in mailbox
order with a receipt each; a task whose answer runs the native tool continues and completes while a busy
worker refuses the sleep; a cancelled task closes its model stream, ends with one ``agent_end``, reaches
no caller and leaves no receipt, and the next ask runs.
"""
from __future__ import annotations

import hashlib
from pathlib import Path
import re
import threading
import time
import uuid

from omp_fixture_classifier import anchor_of, without_reminders

CALLER, WORKER = 'alpha', 'beta'
WINDOW = 'main'
RESTING = ('cold', 'hibernated')  # the states in which a worker holds no child
HELD = 'first'  # the marker the model's tool call carries
# Bytes as ``tmux -H`` takes them: a bracketed paste, its end, and the paste's own line end.
PASTE, PASTE_END, PASTE_RETURN = '1b5b3230307e', '1b5b3230317e', '0d0a'
# An OSC 52 clipboard answer, as a terminal sends it unsolicited.
TERMINAL_REPLY = '1b5d35323b633b6332566a636d5607'
PASS_S = 12  # longer than the daemon's residency pass: the only rhythm at which an idle worker is judged
RECENT_S = 1.2  # longer than the worker counts its keyboard in use after a key
ASK_S = 60  # an ask returns once the daemon admitted it
ACCEPTED = re.compile(r'^accepted job=(\S+) target=(\S+)$', re.MULTILINE)
ITEM = re.compile(r'^inbox_item: .*? job=(\S+)', re.MULTILINE)


def digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


EMPTY = digest('')


def same(*pairs):
    """Assert each observed value equals the one it must have; a negative proof's whole body."""
    for value, want in pairs:
        assert value == want, (value, want)


def fields(text: str) -> dict:
    """The ``key: value`` lines of one CLI answer, as the CLI renders a mapping; the first value of a key."""
    found = {}
    for line in text.splitlines():
        key, separator, value = line.partition(': ')
        if separator and key not in found:
            found[key] = value
    return found


class Input:
    """The scenarios over one launched project; ``p`` is the driver's Project."""

    def __init__(self, p):
        self.p, self.loop = p, p.loop
        self.owner = {}  # each worker's pane process and kernel birth, as this scenario first read them
        self.session = {}  # each worker's one native session
        self.seen = set()  # every hibernation instance observed: a record is never reused
        self.tasks = []  # every task the model answered, in order: each stays in the model context

    def model(self):
        import omp_project_model
        return omp_project_model

    # -- what a person or an operator sees ------------------------------------------------------------

    def row(self, n=WORKER) -> dict:
        """``n``'s row of the residency panel: its state, reason and how its last manual operation ended."""
        return self.p.state(n)

    def state(self, n=WORKER) -> str:
        return self.row(n)['state']

    def child(self, n=WORKER):
        """The pid of the native child; ``None`` while the worker holds none."""
        return self.p.identity(n)['child']

    def bind(self, n=WORKER) -> None:
        """The worker's pane process and kernel birth as they are when this scenario first reads them."""
        who = self.p.identity(n)
        self.owner.setdefault(n, (who['worker'], who['birth']))

    def same_worker(self, n=WORKER) -> bool:
        """The pane is still the same worker process this scenario bound."""
        who = self.p.identity(n)
        return (who['worker'], who['birth']) == self.owner[n]

    def born(self, pid) -> int:
        """The kernel start time of ``pid``: what a later sample proves has exited, a reused pid apart."""
        return self.p.start_ticks(pid)

    def exited(self, pid, born) -> bool:
        try:
            return self.born(pid) != born
        except OSError:  # ProcessLookupError for a zombie, FileNotFoundError for a pid already reaped
            return True

    def live(self, n=WORKER) -> dict:
        """The native observer's last sample of the child that is live now; ``{}`` until that child reported."""
        return self.model().observe(self.p, n) if self.child(n) else {}

    def draft(self, n=WORKER):
        """The SHA-256 of the live child's editor text; ``None`` while no live child has reported."""
        return self.model().editor(self.p, n)

    def idle(self, n=WORKER) -> bool:
        return self.live(n).get('idle') is True

    def empty_and_idle(self, n=WORKER) -> bool:
        return self.model().empty_and_idle(self.p, n)

    def published(self, n=WORKER, text='') -> bool:
        """The daemon published one live child whose native editor holds exactly ``text``, unsent."""
        return self.state(n) == 'resident' and self.draft(n) == digest(text)

    def record(self, n=WORKER):
        """The daemon's hibernation record of ``n`` as it is on disk; ``None`` while ``n`` holds none."""
        return self.p.checkpoint(n)

    def note_checkpoint(self, n=WORKER) -> dict:
        """The record of a sleep just observed: it seals ``n``'s one native session and a never-seen instance."""
        saved = self.record(n)
        assert saved and saved['phase'] == 'hibernated', saved and saved.get('phase')
        session = saved['checkpoint']['session_id']
        assert self.session.get(n, session) == session, 'another session was sealed'
        assert saved['previous'] not in self.seen, 'a hibernation record was reused'
        self.session[n] = session
        self.seen.add(saved['previous'])
        return saved

    def frame(self, n=WORKER) -> tuple[str, ...]:
        """The pane's visible text, line by line, as its terminal shows it now."""
        return self.p.frame(n)

    def visible(self, n, text) -> bool:
        return any(text in line for line in self.frame(n))

    def session_text(self, n, role) -> list[str]:
        """The text of every message of ``role`` in the native session, in order."""
        return self.model().session_text(self.p, n, role)

    def receipts(self, job_id=None) -> list[dict]:
        """The caller's native receipt entries answering ``job_id``, or every one of them."""
        return self.model().receipts(self.p, job_id, CALLER)

    def events_log(self, n=WORKER) -> Path:
        return self.wait('completion events log', lambda: self.model().events(self.p, n), timeout=30)

    def offset(self, n=WORKER) -> int:
        return self.events_log(n).stat().st_size

    def events_since(self, n, offset) -> list[dict]:
        """The completion events of ``n`` appended since ``offset`` bytes."""
        return self.model().events_since(self.p, n, offset)

    def mailbox(self, n=WORKER) -> tuple:
        """What ``ccb queue <n> --detail`` lists of ``n``'s mailbox: every event still pending, ``(job, status)`` in order."""
        events = self.p.queue(n).get('agent', {}).get('queued_events') or []
        return tuple((event.get('job_id'), event.get('status'))
                     for event in sorted(events, key=lambda event: event['position']))

    def held(self, n=WORKER) -> bool:
        """The native hold tool is running with the marker the model's call carried."""
        return self.model().held(self.p, n) == HELD

    # -- the keyboard ---------------------------------------------------------------------------------

    def type(self, n, text):
        """Type text the way a terminal sends it: literal UTF-8 in one tmux write."""
        self.p.tmux('send-keys', '-t', self.p.pane(n), '-l', text)

    def press(self, n, key):
        """One named key, as tmux renders it for the pane: Enter, BSpace, Up, F8, ..."""
        self.p.tmux('send-keys', '-t', self.p.pane(n), key)

    def raw(self, n, *hexes):
        """Exact bytes, each argument one tmux write: ``1b57`` is Alt+Shift+W as a terminal sends it.
        tmux reads ``-H`` as one byte, so every byte carries its own flag."""
        for value in hexes:
            keys = [flag for byte in bytes.fromhex(value) for flag in ('-H', f'{byte:02x}')]
            self.p.tmux('send-keys', '-t', self.p.pane(n), *keys)

    def release_tool(self, n=WORKER) -> None:
        """Let the native hold tool return."""
        self.model().release_tool(self.p, n)

    # -- the project's own control plane ---------------------------------------------------------------

    def cli(self, *args) -> str:
        """One project CLI answer, as the user reads it."""
        result = self.p.run(*args)
        assert result.returncode == 0, f'ccb {" ".join(args)} exited {result.returncode}: {result.stderr.strip()[-300:]}'
        return result.stdout

    def manual(self, action, n=WORKER) -> dict:
        """A panel sleep or wake, as the memory panel sends it; the row is how it ended."""
        answer = self.p.residency(action, n)
        assert answer.get('status') == 'accepted', answer

        def ended():
            row = self.row(n)
            return row if row.get('last_action') == action and not row.get('pending') else None

        return self.wait(f'manual {action} of {n} ended', ended, timeout=45)

    def accepted(self, proc, target) -> str:
        """The job id the ask CLI printed for one submitted ask."""
        out, _ = proc.communicate(timeout=ASK_S)
        assert proc.returncode == 0, f'ask exited {proc.returncode}: {out.strip()[-300:]}'
        match = ACCEPTED.search(out)
        assert match and match.group(2) == target, out[-300:]
        return match.group(1)

    def ask(self, token, target=WORKER) -> str:
        """The real ask CLI, as alpha asks ``target`` through the project: the job's id once the daemon took it."""
        return self.accepted(self.p.ask(target, token), target)

    def job(self, job_id, status) -> dict:
        """What ``ccb pend <job_id>`` shows of one job, once it reached ``status``."""
        def reached():
            view = self.p.job(job_id)
            return view if view.get('status') == status else None

        return self.wait(f'job {status}', reached, timeout=PASS_S * 4)

    @staticmethod
    def reply(view) -> str:
        """The reply a job carries, as the CLI shows it; ``''`` while it has none."""
        return str(view.get('reply') or '')

    def cancel(self, job_id) -> None:
        row = fields(self.cli('cancel', job_id))
        same((row.get('cancel_status'), 'ok'), (self.p.job(job_id)['status'], 'cancelled'))

    def inbox_jobs(self) -> list[str]:
        """The jobs the caller's pending inbox items name, oldest first: ``pend --inbox`` lists pending only."""
        return ITEM.findall(self.cli('pend', '--inbox', '--detail', CALLER))

    def terminal_delivery(self, receipt) -> dict:
        """A native receipt belongs to the completed reply dispatch back to the caller, not the source task."""
        delivery = receipt['details']['delivery_id']
        view = self.job(delivery, 'completed')
        request = (view.get('job') or {}).get('request') or {}
        same((request.get('message_type'), 'reply_delivery'), (request.get('from_actor'), 'system'),
             (request.get('to_agent'), CALLER), (view.get('target_name'), CALLER))
        return view

    def assert_cancelled(self, job_id, n=WORKER) -> None:
        """The cancelled task reached no one: no receipt, and no pending reply left on an official
        surface — no live mailbox event names the job, and the pending-only inbox names no delivery
        whose reply header answers it."""
        assert not self.receipts(job_id), 'a cancelled task left a receipt'
        for name in (CALLER, n):
            for event in self.p.queue(name).get('agent', {}).get('queued_events') or []:
                assert event.get('job_id') != job_id, 'a cancelled task still sits in a live mailbox'
        for delivery in self.inbox_jobs():
            request = (self.p.job(delivery).get('job') or {}).get('request') or {}
            header = str(request.get('body') or '').split('\n', 1)[0].split()
            assert request.get('message_type') != 'reply_delivery' or f'job={job_id}' not in header, \
                'a cancelled task left a pending reply'

    # -- waiting --------------------------------------------------------------------------------------

    @staticmethod
    def safe(read, *args):
        """A diagnostic read: a dead pane or a gone private server is reported, never raised."""
        try:
            return read(*args)
        except Exception as error:
            return f'<{type(error).__name__}>'

    def diagnose(self, label) -> None:
        """Why a wait ended: the ledger, both rows, both identities, beta's mailbox and the tail of its pane."""
        p = self.p
        p.log('timeout', where=label, ledger=self.loop.report())
        for n in (CALLER, WORKER):
            p.log('timeout.agent', where=label, name=n, row=self.safe(self.row, n), identity=self.safe(p.identity, n))
        p.log('timeout.mailbox', where=label, mailbox=self.safe(self.mailbox))
        p.log('timeout.pane', where=label, tail=self.safe(lambda: self.frame()[-12:]))

    def wait(self, label, test, timeout=25):
        """The driver's wait: the first truthy value of ``test``, the ledger accounted for throughout."""
        try:
            return self.p.wait(label, test, timeout=timeout)
        except TimeoutError:
            self.diagnose(label)
            raise

    def window(self, seconds, *pairs):
        """A negative proof held for a bounded window: every observed value keeps its required one."""
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            self.loop.check()
            for observe, want in pairs:
                assert observe() == want, (observe(), want)
            time.sleep(.05)
        self.p.log('window held', seconds=round(seconds, 1), checks=len(pairs))

    def stage(self, label, n=WORKER, **fields) -> None:
        """One transition of the timeline: who owns the pane now, what it holds, and what was proved."""
        who = self.p.identity(n)
        self.p.log(label, pane=who['pane'], worker=who['worker'], child=who['child'], birth=who['birth'],
                   state=self.row(n)['state'], session=(self.session.get(n) or '')[:8], **fields)

    # -- what every turn asserts ----------------------------------------------------------------------

    def assert_turn(self, turn, text) -> None:
        """The model saw exactly what the editor held, as its own user turn."""
        last = turn.primary.prompt
        assert last.role == 'user' and without_reminders(last.text) == text, turn.primary.evidence

    def finish_turn(self, n, turn, offset, mailbox) -> None:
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
        same((self.mailbox(n), mailbox))  # a local prompt became no mailbox job

    def live_frame(self, n=WORKER) -> tuple[str, ...]:
        """The last frame shown while ``n`` is still resident: the frame a cooperative sleep has to retain."""
        assert self.state(n) == 'resident', 'the worker left the resident state before its frame was read'
        last, deadline = self.frame(n), time.monotonic() + PASS_S * 4
        while self.state(n) in ('resident', 'quiescing'):
            self.loop.check()
            assert time.monotonic() < deadline, f'{n} never left the resident state'
            time.sleep(.2)
            last = self.frame(n)
        return last

    def assert_retained(self, n, live, turn) -> None:
        """A childless pane keeps the last native frame: nothing cleared, redrew or replaced it."""
        from provider_backends.omp.worker import BANNER
        sleeping = self.frame(n)
        assert sleeping == live, 'the pane did not keep the last native frame across the sleep'
        assert turn.token in '\n'.join(sleeping) and not any(BANNER in line for line in sleeping)
        self.note_checkpoint(n)
        assert self.child(n) is None and self.same_worker(n), 'the sleep replaced the worker or left a child'
        time.sleep(.6)  # a negative proof: a sleeping pane draws nothing
        assert self.frame(n) == sleeping, 'a sleeping pane redrew'

    def sleep_proof(self, n=WORKER) -> None:
        """``n`` rests, keeps its native session, left its child behind and still owns its pane."""
        self.wait(f'{n} hibernated without a child',
                  lambda: self.state(n) == 'hibernated' and self.child(n) is None, timeout=PASS_S * 4)
        self.note_checkpoint(n)
        assert self.same_worker(n) and self.p.identity(n)['session'] == self.session[n], 'the worker changed'
        same((int(self.p.tmux('display-message', '-p', '-t', self.p.pane(n), '#{pane_pid}')), self.owner[n][0]))

    # -- keyboard -------------------------------------------------------------------------------------

    def cold_wake(self) -> None:
        n = WORKER
        self.wait('beta resting without a child',
                  lambda: self.state(n) in RESTING and self.child(n) is None, timeout=PASS_S * 4)
        resting = self.state(n)
        if resting == 'cold':
            assert self.record(n) is None, 'a worker that never ran holds a hibernation record'
        else:
            # The auto-mode priming task already proved this exit; this is the same sleep before wake.
            saved = self.record(n)
            assert saved['phase'] == 'hibernated' and saved['previous'] in self.seen
            assert saved['checkpoint']['session_id'] == self.session[n]
        requests = len(self.loop.history(n))
        for key in ('Enter', 'Up', 'F8'):  # an empty Enter, arrows and function keys wake nothing
            self.press(n, key)
        self.raw(n, TERMINAL_REPLY)
        self.window(1.5, (lambda: self.state(n), resting), (lambda: self.child(n), None),
                    (lambda: len(self.loop.history(n)), requests))
        draft = '你好 direct-one'
        turn = self.loop.expect(n, draft, kind='direct')
        mailbox = self.mailbox(n)
        self.type(n, '你')  # the first printable character: one wake, and nothing is sent anywhere yet
        self.wait('wake under way', lambda: self.child(n) is not None, timeout=15)
        self.type(n, '好 direct-oneX')
        self.press(n, 'BSpace')  # typeahead is edited as typed: the X never reaches the editor
        self.press(n, 'Enter')  # Enter before publication is never a submission
        self.wait('published with the unsent draft', lambda: self.published(n, draft), timeout=60)
        self.window(.6, (lambda: len(self.loop.history(n)), requests), (lambda: turn.state, 'pending'))
        assert self.visible(n, 'direct-one'), 'the unsent draft is not on the native screen'
        same((self.row(n).get('last_action'), 'wake'), (self.row(n).get('last_result'), 'ok'))  # the key asked for one wake
        offset = self.offset(n)
        self.press(n, 'Enter')  # the deliberate Enter, after the handover
        self.wait('deliberate Enter reached the model', lambda: turn.state == 'open', timeout=20)
        self.assert_turn(turn, draft)
        self.finish_turn(n, turn, offset, mailbox)
        self.session[n] = self.live(n)['session_id']  # the session the first wake opened
        assert self.session_text(n, 'user')[-1] == draft
        live = self.live_frame(n)
        self.wait('automatic sleep with no mailbox',
                  lambda: self.state(n) == 'hibernated' and self.child(n) is None, timeout=PASS_S * 4)
        self.assert_retained(n, live, turn)
        self.stage('keyboard.cold_wake', resting=resting, turn=turn.number)

    def wake_only(self, *keys) -> None:
        n = WORKER
        requests, resting = len(self.loop.history(n)), self.frame(n)
        self.raw(n, *keys[:1])
        if keys[1:]:  # a split shortcut: ESC now, W in a later write, inside the worker's ESC expiry window (200 ms)
            time.sleep(.05)
            self.raw(n, *keys[1:])
        assert self.frame(n) == resting, 'a waking pane cleared or drew over its retained frame'
        self.wait('wake-only restore published', lambda: self.published(n), timeout=60)
        assert self.live(n)['session_id'] == self.session[n], 'another session was restored'
        assert len(self.loop.history(n)) == requests, 'a wake-only key reached the model'
        self.wait('restored editor at rest', lambda: self.empty_and_idle(n), timeout=30)
        row = self.row(n)
        same((row.get('last_action'), 'wake'), (row.get('last_result'), 'ok'), (self.record(n), None))
        self.stage('keyboard.wake_only', keys='+'.join(keys), requests=requests)

    def repeated_prompt(self) -> None:
        n, text = WORKER, 'repeat this prompt'
        first = self.loop.expect(n, text, kind='direct', tool=HELD)
        second = self.loop.expect(n, text, kind='direct')
        self.model().arm_tool(self.p, n)
        for turn in (first, second):
            self.wait('editor empty and idle', lambda: self.empty_and_idle(n), timeout=30)
            mailbox, offset = self.mailbox(n), self.offset(n)
            self.type(n, text)  # live keys: forwarded to OMP's own editor byte for byte
            self.wait('typed text in the native editor', lambda: self.draft(n) == digest(text))
            assert turn.state == 'pending', 'typing alone reached the model'
            self.press(n, 'Enter')
            self.wait('prompt reached the model', lambda: turn.state == 'open', timeout=20)
            self.assert_turn(turn, text)
            turn.release.set()
            if any(step[0] == 'call' for step in turn.steps):
                self.wait('native tool running', self.held, timeout=30)
                child = self.child(n)
                row = self.manual('sleep', n)  # a turn that runs a tool is not asleep
                assert row['last_result'] == 'blocked' and row.get('reason'), row
                same((self.child(n), child), (self.state(n), 'resident'))
                self.release_tool(n)
                self.wait('continuation answered', lambda: len(turn.requests) == 2, timeout=30)
            self.finish_turn(n, turn, offset, mailbox)
        assert [item.kind for item in first.requests] == ['direct', 'continuation'] and not second.calls
        users, assistants = self.session_text(n, 'user'), self.session_text(n, 'assistant')
        assert users.count(text) == 2 and assistants[-2].count(first.token) == 1 \
            and assistants[-1].count(second.token) == 1, 'the two identical prompts are not two turns'
        self.stage('keyboard.repeated_prompt', turns=[first.number, second.number])

    def split_paste(self) -> None:
        n = WORKER
        time.sleep(RECENT_S)  # the keyboard at rest: the worker refuses an exit within a second of a key
        row = self.manual('sleep', n)
        assert row['last_result'] == 'ok', row
        self.wait('asleep', lambda: self.state(n) == 'hibernated' and self.child(n) is None, timeout=30)
        self.note_checkpoint(n)
        accepted = ('pasted line one\npasted line two', 'pasted line one pasted line two')
        turn = self.loop.expect(n, 'pasted line one', kind='direct')  # the first line names either form
        requests, mailbox = len(self.loop.history(n)), self.mailbox(n)
        self.raw(n, PASTE)
        self.type(n, 'pasted line one')
        self.raw(n, PASTE_RETURN)  # the paste's own line end: content, never a submission
        self.wait('published with the paste still open',
                  lambda: self.state(n) == 'resident' and self.draft(n) is not None, timeout=60)
        self.window(.6, (lambda: self.draft(n), EMPTY))  # half a paste is never delivered
        self.type(n, 'pasted line two')
        self.raw(n, PASTE_END)
        self.wait('the whole paste in the editor once',
                  lambda: self.draft(n) in {digest(text) for text in accepted}, timeout=15)
        assert turn.state == 'pending' and len(self.loop.history(n)) == requests, 'a paste reached the model'
        pasted = next(text for text in accepted if self.draft(n) == digest(text))  # read before submission clears it
        offset = self.offset(n)
        self.press(n, 'Enter')
        self.wait('pasted prompt reached the model', lambda: turn.state == 'open', timeout=20)
        self.assert_turn(turn, pasted)
        self.finish_turn(n, turn, offset, mailbox)
        assert self.session_text(n, 'user')[-1] in accepted
        self.stage('keyboard.split_paste', turn=turn.number)

    def draft_refuses_sleep(self) -> None:
        n = WORKER
        self.wait('editor empty and idle', lambda: self.empty_and_idle(n), timeout=30)
        child = self.child(n)
        self.type(n, 'held draft')
        self.wait('unsent draft in the editor', lambda: self.draft(n) == digest('held draft'))
        # The daemon's next pass judges the pane idle and refuses the exit: the row says so, and nothing moved.
        self.wait('the automatic exit refused the draft', lambda: self.row(n).get('reason') == 'draft_pending',
                  timeout=PASS_S * 2)
        same((self.state(n), 'resident'), (self.child(n), child), (self.record(n), None),
             (self.draft(n), digest('held draft')))
        row = self.manual('sleep', n)
        assert row['last_result'] == 'blocked' and row.get('reason') == 'draft_pending', row
        same((self.child(n), child), (self.draft(n), digest('held draft')))  # a refusal touches nothing
        for _ in 'held draft':
            self.press(n, 'BSpace')
        self.wait('editor empty again', lambda: self.draft(n) == EMPTY)
        self.type(n, ' ')  # whitespace alone is an unsent draft too
        self.wait('whitespace draft in the editor', lambda: self.draft(n) == digest(' '))
        row = self.manual('sleep', n)
        assert row['last_result'] == 'blocked' and row.get('reason') == 'draft_pending', row
        same((self.child(n), child), (self.draft(n), digest(' ')))
        self.press(n, 'BSpace')
        self.wait('editor empty', lambda: self.draft(n) == EMPTY)
        time.sleep(RECENT_S)
        row = self.manual('sleep', n)
        assert row['last_result'] == 'ok', row
        self.wait('asleep once nothing is unsent',
                  lambda: self.state(n) == 'hibernated' and self.child(n) is None, timeout=30)
        self.note_checkpoint(n)
        self.stage('keyboard.draft_refuses_sleep')

    def local_and_task(self) -> None:
        n = WORKER
        draft, token = 'local draft while a task waits', uuid.uuid4().hex
        local, task = self.loop.expect(n, draft, kind='direct'), self.loop.expect(n, token)
        mailbox, offset = self.mailbox(n), self.offset(n)
        self.type(n, draft)  # typed into the sleeping pane: the wake carries the draft
        self.wait('woken by the draft', lambda: self.published(n, draft), timeout=60)
        job_id = self.ask(token)  # a mailbox task arrives while the draft is unsent
        self.window(1.5, (lambda: task.state, 'pending'), (lambda: self.draft(n), digest(draft)))
        waiting = self.mailbox(n)
        same((waiting, ((job_id, 'queued'),)))  # the head waits behind the draft, unclaimed
        self.press(n, 'Enter')  # the local prompt is submitted while the task waits
        self.wait('local prompt reached the model', lambda: local.state == 'open', timeout=20)
        self.assert_turn(local, draft)
        self.window(1.0, (lambda: task.state, 'pending'))
        self.finish_turn(n, local, offset, waiting)  # the queued task's own job is the only entry
        self.wait('task reached the model after the local turn', lambda: task.state == 'open', timeout=90)
        last = task.primary.prompt
        assert anchor_of(last.text) and token in last.text and draft not in last.text, 'the task carried the local prompt'
        task.release.set()
        view = self.job(job_id, 'completed')
        self.wait('receipt delivered', lambda: self.receipts(job_id), timeout=PASS_S * 4)
        receipt = self.receipts(job_id)
        assert len(receipt) == 1 and task.reply in receipt[0]['content'] and local.token not in receipt[0]['content'], \
            "the task's receipt is not the task's own reply"
        assert task.token in self.reply(view) and draft not in self.reply(view), "the job's reply is not the task's own"
        self.terminal_delivery(receipt[0])
        rows = self.model().records(self.p, n)
        task_rows = [(i, row) for i, row in enumerate(rows) if row.get('type') == 'custom_message'
                     and row.get('customType') == 'ccb-task' and row.get('details', {}).get('delivery_id') == job_id]
        assert len(task_rows) == 1, 'the task was not persisted exactly once'
        index, entry = task_rows[0]
        body = without_reminders(entry['content'])
        assert anchor_of(body) == job_id and token in body and draft not in body
        assert entry['details']['body_sha256'] == digest(entry['content'])
        assert self.session_text(n, 'user')[-1] == draft, 'the task replaced the native user turn'
        before = [row['message'] for row in rows[:index] if row.get('type') == 'message']
        after = [row['message'] for row in rows[index + 1:] if row.get('type') == 'message']
        assert before[-1]['role'] == 'assistant' and local.token in str(before[-1]['content'])
        assert after[0]['role'] == 'assistant' and task.token in str(after[0]['content'])
        self.tasks.append(token)
        self.stage('keyboard.local_and_task', job=job_id, turns=[local.number, task.number])

    def cancel_with_draft(self) -> None:
        n, loop = WORKER, self.loop
        before = len(loop.history(n, 'task'))
        token, draft = uuid.uuid4().hex, 'typed while the task ran'
        task, local = loop.expect(n, token), loop.expect(n, draft, kind='direct')
        loop.cancelling, loop.disconnected = True, threading.Event()
        try:
            job_id = self.ask(token)
            self.wait('cancellable request', lambda: task.state == 'open', timeout=90)
            same((self.p.job(job_id)['status'], 'running'))
            self.type(n, draft)
            self.wait('draft during the task', lambda: self.draft(n) == digest(draft))
            self.cancel(job_id)
            self.wait('native stream cancelled', loop.disconnected.is_set, timeout=8)
            assert len(loop.history(n, 'task')) == before + 1 and task.state == 'aborted'
        finally:
            loop.cancelling = False
        self.wait('cancelled turn ended, draft kept',
                  lambda: self.idle(n) and self.draft(n) == digest(draft), timeout=15)
        mailbox, offset = self.mailbox(n), self.offset(n)
        self.press(n, 'Enter')  # the kept draft is a local turn of its own
        self.wait('local prompt reached the model', lambda: local.state == 'open', timeout=20)
        self.assert_turn(local, draft)
        self.finish_turn(n, local, offset, mailbox)
        same((self.p.job(job_id)['status'], 'cancelled'))  # a cancelled task never completed
        live = self.live_frame(n)
        self.wait('automatic sleep after the cancelled task',
                  lambda: self.state(n) == 'hibernated' and self.child(n) is None, timeout=PASS_S * 4)
        self.assert_retained(n, live, local)
        self.assert_cancelled(job_id, n)  # no receipt, and no pending reply on either official surface
        self.stage('keyboard.cancel_with_draft', job=job_id, turns=[task.number, local.number])

    def keyboard(self) -> None:
        n = WORKER
        self.bind(n)
        # A person's window, wide enough for a draft and a reply to stay on one line of the native screen.
        self.p.tmux('resize-window', '-t', WINDOW, '-x', '140', '-y', '40')
        self.wait('beta observed', lambda: self.state(n) != 'unknown', timeout=90)
        if self.row(n)['mode'] == 'auto':  # the eager worker: resident from its launch, no durable history until a task ran
            self.wait('eager worker has its child', lambda: self.child(n) is not None, timeout=120)
            self.task_round(1, resting=False)
        self.cold_wake()
        self.wake_only('1b', '57')  # the wake shortcut in two reads
        self.repeated_prompt()
        self.split_paste()
        self.draft_refuses_sleep()
        self.local_and_task()
        self.cancel_with_draft()
        self.loop.settle()
        self.p.log('keyboard passed', model=self.loop.counts(),
                   turns=[f'{turn.kind}:{turn.state}' for turn in self.loop.turns], instances=len(self.seen))

    # -- mailbox --------------------------------------------------------------------------------------

    def task_round(self, count, *, resting=True) -> None:
        """``count`` concurrent asks: one native request each, in mailbox order, then a receipt for each."""
        n, loop = WORKER, self.loop
        if resting:
            self.wait(f'{n} resting', lambda: self.state(n) in RESTING and self.child(n) is None, timeout=PASS_S * 4)
        before = len(loop.history(n, 'task'))
        tokens = [uuid.uuid4().hex for _ in range(count)]
        turns = [loop.expect(n, token) for token in tokens]
        asks = [self.p.ask(n, token) for token in tokens]  # concurrent: every ask is submitted before one is read
        jobs = dict(zip((self.accepted(ask, n) for ask in asks), tokens))
        self.wait('native request', lambda: any(turn.state == 'open' for turn in turns), timeout=90)
        child, born = self.child(n), self.born(self.child(n))

        def whole():  # every ask still pending, in mailbox order: the whole round
            order = self.mailbox(n)
            return order if {job for job, _ in order} == set(jobs) else None

        order = self.wait('mailbox holds every ask', whole, timeout=15)
        sequence = [jobs[job] for job, _ in order]  # the tasks in mailbox order
        assert all(status == 'queued' for _, status in order[1:]), 'a second task was claimed while the first ran'
        same((order[0][1], 'delivering'))  # the head alone is claimed, for the request the model has open
        assert len(loop.history(n, 'task')) == before + 1, 'more than one task ran at once'
        # A worker running a task does not hibernate: it stays resident, the same child, for longer than a
        # natural sleep takes, and refuses the sleep it is asked for.
        busy = self.p.timing['idle_s'] + 2 * self.p.timing['probe_interval_s'] + 1
        self.window(busy, (lambda: self.state(n), 'resident'), (lambda: self.child(n), child),
                    (lambda: len(loop.history(n, 'task')), before + 1))
        row = self.manual('sleep', n)
        assert row['last_result'] == 'blocked' and row.get('reason'), row
        same((self.child(n), child), (self.state(n), 'resident'))
        for token in sequence:
            turn = turns[tokens.index(token)]
            self.wait('task reached the model', lambda: turn.state == 'open', timeout=90)
            assert [other.number for other in loop.open_turns(n)] == [turn.number], 'more than one task ran at once'
            turn.release.set()
        self.sleep_proof(n)
        assert self.exited(child, born), 'the native child outlived its hibernation'
        for job, token in jobs.items():
            turn = turns[tokens.index(token)]
            assert turn.token in self.reply(self.job(job, 'completed')), 'the job did not answer its own task'
            self.wait('receipt delivered', lambda: self.receipts(job), timeout=PASS_S * 4)
            receipt = self.receipts(job)
            assert len(receipt) == 1 and turn.reply in receipt[0]['content'], 'the receipt is not the task reply'
            self.terminal_delivery(receipt[0])
        actual = loop.history(n, 'task')[before:]
        assert len(actual) == count, (len(actual), count, loop.report())
        for item, token in zip(actual, sequence):  # FIFO: the model saw each task as the mailbox ordered it
            last = item.prompt
            assert anchor_of(last.text) and token in last.text and item.turn.marker == token, 'a request carried the wrong task'
            assert all(seen in item.shape.raw for seen in self.tasks), 'earlier tasks left the model context'
        received = self.receipts()
        assert len(received) == len(self.tasks) + count == len({entry['details']['delivery_id'] for entry in received})
        assert len({self.model().receipt_source(entry) for entry in received}) == len(received), \
            'one receipt answered two tasks'
        assert all('local confirmation' in entry['content'] for entry in received)
        self.tasks.extend(sequence)
        self.stage('mailbox.task_round', count=count, jobs=list(jobs))

    def tool_task(self) -> None:
        """A task whose answer runs the native tool: one continuation, and no sleep while the tool runs."""
        n, loop = WORKER, self.loop
        token = uuid.uuid4().hex
        turn = loop.expect(n, token, tool=HELD)
        self.model().arm_tool(self.p, n)
        offset = self.offset(n)
        job_id = self.ask(token)
        self.wait('task reached the model', lambda: turn.state == 'open', timeout=90)
        child = self.child(n)
        turn.release.set()
        self.wait('native tool running', self.held, timeout=30)
        row = self.manual('sleep', n)  # a worker running a tool is not asleep
        assert row['last_result'] == 'blocked' and row.get('reason'), row
        same((self.child(n), child), (self.state(n), 'resident'))
        self.release_tool(n)
        self.wait('continuation answered', lambda: len(turn.requests) == 2, timeout=30)
        view = self.job(job_id, 'completed')
        self.wait('receipt delivered', lambda: self.receipts(job_id), timeout=PASS_S * 4)
        assert [item.kind for item in turn.requests] == ['task', 'continuation']
        types = [row['type'] for row in self.events_since(n, offset)]
        assert 'tool_start' in types and 'tool_end' in types, types
        assert turn.token in self.reply(view) and turn.reply in self.receipts(job_id)[0]['content']
        self.terminal_delivery(self.receipts(job_id)[0])
        self.tasks.append(token)
        self.sleep_proof(n)
        self.stage('mailbox.tool_task', job=job_id, turn=turn.number)

    def cancel_task(self) -> None:
        """A cancelled task closes its model stream, reaches no caller, leaves no receipt; the next ask runs."""
        n, loop = WORKER, self.loop
        before, offset = len(loop.history(n, 'task')), self.offset(n)
        caller_receipts = self.receipts()
        caller_requests = loop.history(CALLER, 'caller')
        token = uuid.uuid4().hex
        turn = loop.expect(n, token)
        loop.cancelling, loop.disconnected = True, threading.Event()
        try:
            job_id = self.ask(token)
            self.wait('cancellable request', lambda: turn.state == 'open', timeout=90)
            same((self.p.job(job_id)['status'], 'running'))
            self.cancel(job_id)
            self.wait('native stream cancelled', loop.disconnected.is_set, timeout=8)
            assert len(loop.history(n, 'task')) == before + 1 and turn.state == 'aborted'
        finally:
            loop.cancelling = False
        self.sleep_proof(n)
        assert self.receipts() == caller_receipts, 'a cancelled task left a native receipt'
        assert loop.history(CALLER, 'caller') == caller_requests, 'a cancelled task triggered a caller turn'
        assert [row['type'] for row in self.events_since(n, offset)].count('agent_end') == 1
        self.task_round(1, resting=False)
        assert len(loop.history(n, 'task')) == before + 2 and self.p.job(job_id)['status'] == 'cancelled'
        self.assert_cancelled(job_id, n)  # no receipt, and no pending reply on either official surface
        self.stage('mailbox.cancel_task', job=job_id)

    def run_mailbox(self) -> None:
        n = WORKER
        self.bind(n)
        self.wait('beta observed', lambda: self.state(n) != 'unknown', timeout=90)
        self.task_round(1, resting=self.state(n) in RESTING)  # first task: the wake (or the eager worker), a receipt, sleep
        self.task_round(1)  # the next: the original session resumes with the first task still in the context
        self.task_round(3)  # concurrent asks: one at a time, in mailbox order
        self.tool_task()
        self.cancel_task()
        self.loop.settle()
        self.p.log('mailbox passed', model=self.loop.counts(),
                   turns=[f'{turn.kind}:{turn.state}' for turn in self.loop.turns], instances=len(self.seen))


def keyboard(p) -> None:
    """A person at beta's pane: type, paste, wake, sleep, and share the pane with one mailbox task."""
    Input(p).keyboard()


def mailbox(p) -> None:
    """Alpha asks beta: wake, one native request per task in mailbox order, a tool, a receipt, and a cancellation."""
    Input(p).run_mailbox()
