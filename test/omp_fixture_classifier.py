"""Request ledger, classifier and loopback model of the isolated OMP worker fixtures.

Every OMP actor of ``omp_worker_smoke.py`` and ``omp_worker_keyboard_smoke.py`` calls one
:class:`Provider` here, on one loopback port. Each HTTP request is recorded under one lock before
it is answered: its sequence, the actor, the normalized messages (roles, text, tool calls), the
offered tools and, once the answer has left, how it was disposed of. What a request *is* is decided
from its structure alone:

``task``          the agent loop's inference for a dispatched mailbox task: the fixture tool is
                  offered and the final user turn carries the request anchor and a token the rig
                  registered for this actor
``direct``        the same inference for text a person typed into the native editor: the fixture
                  tool is offered and the final user turn carries a registered draft
``continuation`` the next inference of an open turn: the tool results it ends with answer calls
                  the provider itself issued, and the conversation since that turn's user message
                  is unchanged
``caller``        another actor's turn over a reply that carries a registered reply marker
``metadata``      a side request proven by its own positive shape (OMP's session-title fork, a key probe,
                  OMP's composer-prediction side turn in exactly the shape observed on the wire)
``unknown``       anything else: recorded, answered harmlessly, and failed by ``check`` and ``settle``

Nothing is inferred from what was seen before (a recurring token is a new occurrence with its
own sequence), from a substring of the last message alone, or from the request's ordinal. A
reminder OMP injects as its own message never hides a turn that carries substantive text.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import http.server
import json
import re
import select
import threading
import time

TOOL = 'ccb_fixture_hold'  # the tool only the fixture extension registers: the agent loop alone offers it
TOOL_FIELD = 'fixture_marker'  # its parameter; a tool of that name without it is not the fixture's
MODEL_ROUTE = '/v1/chat/completions'
MODEL = 'fixture'
DISCONNECT_S = 15.0  # how long a cancelled task may take to close its model stream
LIMIT = 4 * 1024 * 1024
# OMP's session-title side turn names itself in its first system instruction: the title function,
# or the small-card heading that asks for the same title with an icon.
TITLE_HEAD = re.compile(r'You are a title function for a coding agent|You head coding-agent session titles with a small card')
ANCHOR = re.compile(r'CCB_REQ_ID:\s*(\S+)')


def content_text(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = [content_text(item.get('text') if isinstance(item, dict) else item) for item in content]
        return '\n'.join(part for part in parts if part)
    return ''

def anchor_of(text: str) -> str:
    """The request anchor when the first line of a prompt is exactly ``CCB_REQ_ID: <id>``."""
    head = text.split('\n', 1)[0].strip() if text else ''
    match = ANCHOR.fullmatch(head)
    return match.group(1) if match else ''


REMINDER = re.compile(r'\s*<system-reminder>.*?</system-reminder>', re.DOTALL)


def injected(message: Message) -> bool:
    """A reminder OMP itself injected as its own message: pure reminder text, nothing else.

    A reminder that shares a message with substantive text stays the text of whoever wrote it.
    """
    return bool(message.text.strip()) and without_reminders(message.text) == ''


def without_reminders(text: str) -> str:
    """A prompt as its author wrote it: OMP's own reminder blocks removed."""
    return REMINDER.sub('', text).strip()


def user_turn(messages) -> int | None:
    """Index of the current user turn: the last one that is not a reminder OMP injected."""
    turns = [index for index, message in enumerate(messages) if message.role == 'user' and not injected(message)]
    return turns[-1] if turns else None


# OMP's composer-prediction side turn, in exactly the shape observed on the wire: a pure reminder
# carrying this ephemeral side-channel text precedes a final user turn that strips to this envelope.
# Anything else — a lookalike, an edited instruction, a repeated or trailing turn — stays unknown;
# the answer is the sentinel the installed controller reads back as "no suggestion".
EPHEMERAL = ('<system-reminder>\n'
             'Ephemeral side-channel turn; reuses current conversation context.\n'
             'Tool catalog attached only to keep prompt cache warm; tools NOT available this turn.\n'
             'Do NOT emit tool calls; reply plain text only. Tool calls discarded without execution.\n'
             '</system-reminder>')
NO_PREDICTION = 'NO_PREDICTION'
PREDICTION = ('<composer-prediction>\n'
              "Predict the user's next message in this conversation. Reply with that message only, "
              'exactly as the user would type it.\n'
              '- Write as the user: their voice, language, tone, and typical length, judged only from '
              'messages they typed themselves. Mirror how they phrase requests.\n'
              '- Follow up on the latest assistant reply: approve, redirect, ask for the next step, or '
              'report a result.\n'
              '- One line. No quotes, preamble, or markdown.\n'
              '- Keep it short; usually under 20 words.\n'
              '- The user is the person at the keyboard. Messages attributed to another agent, session, '
              'or tool are relayed, not theirs: `<irc>` blocks, and pasted notes headed with a sender '
              '(e.g. "Note from the build session: \u2026", "From LEAD: \u2026"). Never predict a relay '
              "or write in its sender's voice.\n"
              f'- No confident guess: reply exactly {NO_PREDICTION}\n'
              '</composer-prediction>')


@dataclass(frozen=True)
class Call:
    id: str
    name: str


@dataclass(frozen=True)
class Message:
    role: str
    text: str
    calls: tuple[Call, ...] = ()  # an assistant turn's tool calls
    call_id: str = ''  # a tool result: the call it answers


@dataclass(frozen=True)
class Shape:
    """The structure of one request, without headers or credentials."""

    messages: tuple[Message, ...]
    tools: tuple[str, ...]  # the function names offered
    fixture: bool  # the fixture tool is offered with its own schema
    stream: bool
    bound: int | None  # the token bound the request names, if any
    usage: bool  # the client asked for OpenAI's final usage chunk
    raw: str  # every text of the request, for the "still in the model context" proofs


def normalize(body) -> Shape:
    body = body if isinstance(body, dict) else {}
    messages = []
    for item in body.get('messages') or []:
        if not isinstance(item, dict):
            continue
        calls = tuple(Call(str(call.get('id') or ''), str((call.get('function') or {}).get('name') or ''))
                      for call in item.get('tool_calls') or [] if isinstance(call, dict))
        messages.append(Message(str(item.get('role') or '?'), content_text(item.get('content')), calls,
                                str(item.get('tool_call_id') or '')))
    tools, fixture = [], False
    for tool in body.get('tools') or []:
        function = tool.get('function') if isinstance(tool, dict) else None
        if not isinstance(function, dict):
            continue
        tools.append(str(function.get('name') or ''))
        parameters = function.get('parameters')
        properties = parameters.get('properties') if isinstance(parameters, dict) else None
        if tools[-1] == TOOL and isinstance(properties, dict) and TOOL_FIELD in properties:
            fixture = True
    bound = next((body[key] for key in ('max_tokens', 'max_completion_tokens')
                  if isinstance(body.get(key), int) and not isinstance(body.get(key), bool)), None)
    usage = isinstance(body.get('stream_options'), dict) and body['stream_options'].get('include_usage') is True
    return Shape(tuple(messages), tuple(tools), fixture, body.get('stream') is True, bound, usage,
                 '\n'.join(message.text for message in messages))


def _title(shape: Shape) -> bool:
    """OMP's session-title fork: its own instruction, one data-wrapped user turn, no tools, a token bound."""
    messages = shape.messages
    heads = 0
    while heads < len(messages) and messages[heads].role == 'system':
        heads += 1
    if not heads or TITLE_HEAD.match(messages[0].text.lstrip()) is None:
        return False
    roles = [message.role for message in messages[heads:]]
    return (roles in (['user'], ['user', 'assistant'])
            and messages[heads].text.lstrip().startswith(('<user>', '<chat>')))


def _probe(shape: Shape) -> bool:
    """A provider key probe: the single word ``ping`` under a one-token bound."""
    return (len(shape.messages) == 1 and shape.messages[0].role == 'user'
            and shape.messages[0].text.strip() == 'ping' and shape.bound == 1)


class Turn:
    """One inference the rig registered: what the model answers, and when."""

    def __init__(self, number: int, actor: str, kind: str, marker: str, steps: tuple, hold: float, token: str):
        self.number, self.actor, self.kind, self.marker = number, actor, kind, marker
        self.steps, self.hold, self.token = steps, hold, token
        self.reply = f'local confirmation {token}' if kind == 'task' else f'local direct reply {token}'
        self.release = threading.Event()
        self.state = 'pending'  # pending -> open -> done | aborted; or abandoned before it opened
        self.reason = ''  # why an inference was abandoned, when the rig itself proves it never ran
        self.requests: list[Record] = []  # the primary request, then each continuation
        self.calls: dict[str, str] = {}  # tool-call id the provider issued -> tool name

    @property
    def primary(self) -> Record:
        return self.requests[0]

    def __repr__(self):
        return f'Turn({self.number}, {self.actor}, {self.kind}, {self.state}, requests={len(self.requests)})'


@dataclass
class Record:
    seq: int
    at: float
    actor: str
    path: str
    shape: Shape
    kind: str = 'unknown'
    turn: Turn | None = None
    evidence: dict = field(default_factory=dict)  # which rule decided, and why the others did not
    disposition: str = 'open'  # open | held | answered | aborted | failed

    @property
    def prompt(self) -> Message:
        """The current user turn of the request: what a person typed or the daemon dispatched."""
        return self.shape.messages[user_turn(self.shape.messages)]


class Ledger:
    """Every request of one run, classified as it arrives and proved complete when it ends."""

    def __init__(self):
        self.lock = threading.RLock()
        self.records: list[Record] = []
        self.turns: list[Turn] = []
        self.failures: list[str] = []
        self.cancelling = False  # a task's stream is to be closed by the provider, never answered
        self.disconnected = threading.Event()  # the provider saw that cancelled stream close

    def expect(self, actor: str, marker: str, *, kind: str = 'task', tool: str | None = None,
               hold: float = 90.0) -> Turn:
        """Register one inference before the rig causes it: ``marker`` is a task's token or the typed draft."""
        with self.lock:
            number = len(self.turns) + 1
            token = f'FXR-{number:04d}'
            if tool is None:
                steps = (('text', f'local confirmation {token}' if kind == 'task' else f'local direct reply {token}'),)
            else:
                steps = (('text', f'holding the fixture tool for {token}'),
                         ('call', f'fxcall-{number}', TOOL, json.dumps({TOOL_FIELD: tool})))
            turn = Turn(number, actor, kind, marker, steps, hold, token)
            if not hold:
                turn.release.set()
            self.turns.append(turn)
            return turn

    def record(self, actor: str, path: str, body) -> Record:
        """Record and classify one request; a diagnostic fault never keeps it from being recorded."""
        with self.lock:
            try:
                shape = normalize(body)
            except Exception as error:
                shape = Shape((), (), False, False, None, False, '')
                self.failures.append(f'unreadable request of {actor}: {type(error).__name__}')
            item = Record(len(self.records) + 1, time.monotonic(), actor, path, shape)
            self.records.append(item)
            try:
                self._classify(item)
            except Exception as error:  # the run fails on it; the request itself is still answered
                self.failures.append(f'classifier fault on #{item.seq}: {type(error).__name__}: {error}')
            return item

    def _classify(self, item: Record):
        shape, evidence = item.shape, item.evidence
        messages = shape.messages
        evidence.update(roles=[message.role for message in messages], tools=list(shape.tools),
                        fixture_tool=shape.fixture, stream=shape.stream, bound=shape.bound)
        if any(injected(message) for message in messages):
            evidence['reminders'] = sum(1 for message in messages if injected(message))
        last = user_turn(messages)
        # The anchor survives a reminder that shares the prompt's message: judge the stripped text.
        anchor = anchor_of(without_reminders(messages[last].text)) if last is not None else ''
        evidence.update(anchor=bool(anchor))
        if not shape.fixture:
            # Only a side request omits the agent loop's tools, and only its own positive shape proves one.
            if not shape.tools and _title(shape):
                item.kind, evidence['side'] = 'metadata', 'title'
            elif not shape.tools and _probe(shape):
                item.kind, evidence['side'] = 'metadata', 'probe'
            else:
                evidence['refused'] = 'the agent loop tools are absent and no known side-request shape matches'
            return
        if last is not None and any(message.role == 'tool' for message in messages[last + 1:]):
            self._continuation(item, last, evidence)
            return
        if last is not None and self._prediction(item, last, evidence):
            return
        pending = [turn for turn in self.turns if turn.actor == item.actor and turn.state == 'pending'
                   and turn.kind == ('task' if anchor else 'direct')
                   and last is not None and turn.marker in messages[last].text]
        if pending:
            turn = pending[0]  # the oldest registered occurrence, so a repeated token or draft is a new turn
            turn.state, item.kind, item.turn = 'open', turn.kind, turn
            turn.requests.append(item)
            evidence['turn'] = turn.number
            return
        replies = [turn for turn in self.turns if turn.actor != item.actor and turn.token in shape.raw]
        if replies and not anchor:
            # Another actor's turn over a reply this provider wrote: the reply marker is the evidence.
            item.kind = 'caller'
            evidence['turns'] = [turn.number for turn in replies]
            return
        evidence['refused'] = ('no user turn' if last is None else 'no task is registered for this anchor and token'
                               if anchor else 'no registered draft is in the final user turn')

    def _continuation(self, item: Record, last: int, evidence: dict):
        messages = item.shape.messages
        issued = {call.id: call.name for message in messages[last:] for call in message.calls}
        answered = {message.call_id for message in messages[last:] if message.role == 'tool'}
        turn = next((turn for turn in self.turns if turn.actor == item.actor and turn.state == 'open'
                     and issued and all(turn.calls.get(call) == name for call, name in issued.items())), None)
        if turn is None or answered != set(issued):
            evidence['refused'] = 'the tool results answer no call this provider issued'
            return
        previous = turn.requests[-1].shape.messages
        earlier = user_turn(previous)
        context = [message for message in previous[earlier:] if not injected(message)]
        since = [message for message in messages[last:] if not injected(message)]
        if since[:len(context)] != context:
            evidence['refused'] = 'the conversation since the turn began differs from its previous request'
            return
        # What follows is exactly the assistant's calls and their results: nothing else joins the turn.
        roles = [message.role for message in since[len(context):]]
        if (not roles or roles != ['assistant'] * roles.count('assistant') + ['tool'] * roles.count('tool')
                or len(answered) != len([role for role in roles if role == 'tool'])):
            evidence['refused'] = 'messages other than the issued calls and their results follow the turn so far'
            return
        item.kind, item.turn = 'continuation', turn
        turn.requests.append(item)
        evidence['turn'] = turn.number

    def _prediction(self, item: Record, last: int, evidence: dict) -> bool:
        """OMP's composer-prediction side turn, only in exactly the shape observed on the wire:
        a pure reminder carrying the ephemeral side-channel text, then a final user turn that
        strips to the known envelope. A lookalike, an edited instruction, or anything after the
        envelope fails closed here and falls through to the ordinary rules."""
        messages = item.shape.messages
        before = messages[last - 1] if last >= 1 else None
        if (before is None or before.role != 'user' or not injected(before) or EPHEMERAL not in before.text
                or last != len(messages) - 1 or messages[last].role != 'user'
                or without_reminders(messages[last].text) != PREDICTION):
            return False
        item.kind, evidence['side'] = 'metadata', 'prediction'
        return True

    # -- what the provider reports back ------------------------------------------------------

    def issued(self, turn: Turn, call: str, name: str):
        with self.lock:
            turn.calls[call] = name

    def holding(self, item: Record):
        with self.lock:
            item.disposition = 'held'

    def dispose(self, item: Record, disposition: str, finish: str = ''):
        with self.lock:
            if item.disposition != 'failed':
                item.disposition = disposition
            turn = item.turn
            if turn is not None and any(item is other for other in turn.requests) and item.kind != 'caller':
                if disposition == 'aborted':
                    turn.state = 'aborted'
                elif disposition == 'answered' and finish == 'stop':
                    turn.state = 'done'

    def fail(self, item: Record | None, problem: str):
        with self.lock:
            if item is not None:
                item.disposition = 'failed'
            self.failures.append(f'{self.describe(item)}: {problem}' if item is not None else problem)

    def abandon(self, turn: Turn, reason: str):
        """A registered inference the rig knows never reached the model, and why that is the proof."""
        with self.lock:
            assert turn.state == 'pending', f'turn {turn.number} was sent after all'
            turn.state = 'abandoned'
            turn.reason = reason

    # -- what the rig reads -----------------------------------------------------------------

    def history(self, actor: str | None = None, kind: str | None = None) -> tuple[Record, ...]:
        with self.lock:
            return tuple(item for item in self.records if actor in (None, item.actor) and kind in (None, item.kind))

    def open_turns(self, actor: str) -> tuple[Turn, ...]:
        with self.lock:
            return tuple(turn for turn in self.turns if turn.actor == actor and turn.state == 'open')

    def describe(self, item: Record | None) -> str:
        if item is None:
            return ''
        evidence = ' '.join(f'{key}={value!r}' for key, value in item.evidence.items()
                            if key not in ('roles', 'tools'))
        return (f'#{item.seq} {item.actor} {item.path} {item.kind} {item.disposition} '
                f'roles={item.evidence.get("roles")} tools={item.evidence.get("tools")} {evidence}')

    def check(self):
        """Raise on the first request that could not be accounted for."""
        with self.lock:
            problems = list(self.failures) + [self.describe(item) for item in self.records if item.kind == 'unknown']
        if problems:
            raise AssertionError('model requests not accounted for:\n  ' + '\n  '.join(problems))

    def settle(self):
        """Every request classified, every registered inference sent exactly once and finished."""
        with self.lock:
            problems = [f'turn {turn.number}: {turn.kind} {turn.marker!r} of {turn.actor} never reached the model'
                        for turn in self.turns if turn.state == 'pending']
            problems += [f'turn {turn.number} of {turn.actor} never finished' for turn in self.turns if turn.state == 'open']
            problems += [f'turn {turn.number} of {turn.actor} ran {len(turn.requests) - 1} continuations, not the one it registered'
                         for turn in self.turns if turn.state == 'done' and turn.calls
                         and len(turn.requests) != 2]
        self.check()
        if problems:
            raise AssertionError('registered inferences not accounted for:\n  ' + '\n  '.join(problems))

    def counts(self, actor: str | None = None) -> dict:
        with self.lock:
            found: dict[str, int] = {}
            for item in self.records:
                if actor in (None, item.actor):
                    found[item.kind] = found.get(item.kind, 0) + 1
            return found

    def report(self, limit: int = 6) -> str:
        with self.lock:
            turns = [f'{turn.number} {turn.actor} {turn.kind} {turn.state} requests={len(turn.requests)}'
                     for turn in self.turns]
            recent = [self.describe(item) for item in self.records[-limit:]]
        return '\n'.join([f'model requests {self.counts()}', *(f'turn {line}' for line in turns),
                          *(f'recent {line}' for line in recent), *(f'failure {line}' for line in self.failures)])


class Provider(http.server.ThreadingHTTPServer):
    """One loopback port for every actor: ``/<actor>/v1/chat/completions`` is the model route."""

    daemon_threads = True

    def __init__(self, ledger: Ledger):
        super().__init__(('127.0.0.1', 0), Handler)
        self.ledger = ledger
        ledger.port = self.server_port  # where the fixture points its actors' provider
        self.other_routes = 0  # catalogs, probes and prewarms: not model requests
        self.thread = threading.Thread(target=self.serve_forever, kwargs={'poll_interval': .05}, daemon=True)

    @property
    def base(self) -> str:
        return f'http://127.0.0.1:{self.server_port}'

    def start(self) -> Provider:
        self.thread.start()
        return self

    def close(self):
        self.shutdown()
        self.server_close()
        self.thread.join(2)


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'

    def log_message(self, *_):
        pass

    def do_HEAD(self):
        # OMP warms a provider connection with a HEAD; it carries no model request.
        with self.server.ledger.lock:
            self.server.other_routes += 1
        self.send_response(200)
        self.send_header('Content-Length', '0')
        self.end_headers()

    def do_GET(self):
        with self.server.ledger.lock:
            self.server.other_routes += 1
        self.send_error(404)

    def do_POST(self):
        ledger = self.server.ledger
        parts = self.path.split('/', 2)
        _, actor, route = parts + [''] * (3 - len(parts))
        try:
            size = int(self.headers.get('Content-Length') or 0)
            assert 0 < size <= LIMIT, 'invalid request size'
            body = json.loads(self.rfile.read(size))
            route = '/' + route.split('?', 1)[0].split('#', 1)[0]
            assert route == MODEL_ROUTE, f'unknown route {route}'
        except Exception as error:
            ledger.fail(None, f'{actor} {self.path}: {type(error).__name__}: {error}')
            self.send_error(404)
            return
        item = ledger.record(actor, route, body)
        try:
            self.answer(item)
        except (BrokenPipeError, ConnectionResetError):
            ledger.dispose(item, 'aborted')  # the provider closed the stream: a cancelled task, or a dying child
            self.close_connection = True
        except Exception as error:
            ledger.fail(item, f'{type(error).__name__}: {error}')
            self.close_connection = True

    def answer(self, item: Record):
        ledger = self.server.ledger
        if item.kind == 'unknown':
            ledger.fail(item, 'unclassified model request')
            self.stream(item, (('text', 'unclassified fixture request'),), 'stop')
            return
        if item.kind == 'metadata':
            side = item.evidence.get('side')
            text = ('<title>Fixture task</title>' if side == 'title'
                    else NO_PREDICTION if side == 'prediction' else 'pong')
            self.stream(item, (('text', text),), 'stop')
            return
        if item.kind == 'caller':
            number = item.evidence['turns'][0]
            self.stream(item, (('text', f'caller noted FXR-{number:04d}'),), 'stop')
            return
        turn = item.turn
        if item.kind == 'task' and ledger.cancelling:
            self.await_disconnect(item)
            return
        ledger.holding(item)
        if not turn.release.wait(turn.hold):
            ledger.fail(item, 'never released by the rig')
            self.send_error(500)
            return
        if item.kind == 'continuation':
            self.stream(item, (('text', turn.reply),), 'stop')
            return
        calls = any(step[0] == 'call' for step in turn.steps)
        self.stream(item, turn.steps, 'tool_calls' if calls else 'stop', turn)

    def await_disconnect(self, item: Record):
        """A cancelled task: the provider itself must see the client close, and answer nothing."""
        ledger = self.server.ledger
        ledger.holding(item)
        if select.select([self.connection], [], [], DISCONNECT_S)[0]:
            try:
                assert not self.connection.recv(1)
            except ConnectionResetError:
                pass  # an aborted HTTP stream may send RST rather than FIN.
            ledger.dispose(item, 'aborted')
            ledger.disconnected.set()
            return
        ledger.fail(item, 'a cancelled task left its model stream open')

    def stream(self, item: Record, steps: tuple, finish: str, turn: Turn | None = None):
        """One answer: every step as a streamed delta, or the same text as a plain completion."""
        ledger = self.server.ledger
        stamp = dict(id=f'fixture-{item.seq}', created=int(time.time()), model=MODEL)
        texts = ''.join(step[1] for step in steps if step[0] == 'text')
        if not item.shape.stream:
            payload = json.dumps(dict(stamp, object='chat.completion', choices=[
                dict(index=0, message=dict(role='assistant', content=texts), finish_reason=finish)],
                usage=dict(prompt_tokens=1, completion_tokens=1, total_tokens=2))).encode()
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(payload)))
            self.send_header('Connection', 'close')
            self.end_headers()
            self.wfile.write(payload)
            self.wfile.flush()
            ledger.dispose(item, 'answered', finish)
            self.close_connection = True
            return
        self.send_response(200)
        self.send_header('Content-Type', 'text/event-stream')
        self.send_header('Cache-Control', 'no-cache')
        self.send_header('Connection', 'close')
        self.end_headers()

        def chunk(delta, reason=None):
            data = dict(stamp, object='chat.completion.chunk', choices=[dict(index=0, delta=delta, finish_reason=reason)])
            self.wfile.write(('data: ' + json.dumps(data) + '\n\n').encode())

        chunk({'role': 'assistant'})
        for step in steps:
            if step[0] == 'text':
                if step[1]:
                    chunk({'content': step[1]})
            else:
                _, call, name, arguments = step
                ledger.issued(turn, call, name)
                chunk({'tool_calls': [dict(index=0, id=call, type='function',
                                           function=dict(name=name, arguments=arguments))]})
        chunk({}, finish)
        if item.shape.usage:
            self.wfile.write(('data: ' + json.dumps(dict(stamp, object='chat.completion.chunk', choices=[],
                                                         usage=dict(prompt_tokens=1, completion_tokens=3, total_tokens=4))) + '\n\n').encode())
        self.wfile.write(b'data: [DONE]\n\n')
        self.wfile.flush()
        ledger.dispose(item, 'answered', finish)
        self.close_connection = True
