"""Loopback model endpoint and sanitized request history for the residency smoke.

One HTTP server on 127.0.0.1 answers every actor and every wire protocol. An
actor's fixture points its provider at ``http://127.0.0.1:<port>/<actor>`` and
the provider appends its own route. Every request is recorded as a ``Call`` that
holds only times, names, a reason kind and the task tokens the rig registered.
Headers, credentials, session ids and message bodies are never kept.

Contract with ``test/residency_models.py`` (owned by Models), which exposes::

    HANDLERS = {'openai-responses': handler, ...}   # handler(exchange) -> bool, False once the client left
    def config(provider, actor, url)                # pure: {'env': {...}, 'startup_args': (...), 'protocol': ...}
    def files(provider, actor, url, home)           # pure: {relative path under home: str}
    def plant(provider, actor, url, start_cmd)      # {Path: str}, run after the real start command was built
    def json_route(protocol, path, body)            # dict for a non-stream route, else None

``url`` is the actor base without a protocol. A handler answers through
``exchange.answer(text)``, which calls the handler's own ``answer(exchange, text)``;
the only framing primitive is ``exchange.send(data, event=None)``, one flushed SSE
frame. ``exchange.task()`` is True for a request that carries a task token the rig
registered for this actor; ``exchange.wait()`` blocks while the rig holds that task
and returns False once the provider closed a cancelled stream.
"""
from __future__ import annotations

from dataclasses import dataclass
import http.server
import json
import re
import select
import socket
import threading
import time

REPLY = 'local confirmation'
COMPLETIONS = 'openai-completions'
ROUTES = (('/chat/completions', COMPLETIONS), ('/responses', 'openai-responses'), ('/messages', 'anthropic-messages'))
HELD_S = 20.0
MODEL_ROUTES = tuple(suffix for suffix, _ in ROUTES)  # the routes that carry a model turn
LIMIT = 12  # messages of one request whose roles are kept
ANCHOR = 'CCB_REQ_ID:'
TITLE = re.compile(r'^\s*(generate a title for this conversation\b|summar(?:y|ise|ize)\b[^.\n]{0,40}\bconversation\b)', re.IGNORECASE)


def loopback_up() -> None:
    """A fresh network namespace starts with lo down; 127.0.0.1 needs it up."""
    import fcntl
    import socket
    import struct
    request = lambda flags: struct.pack('16sH14s', b'lo', flags, b'\0' * 14)
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        flags = struct.unpack('16sH14s', fcntl.ioctl(sock, 0x8913, request(0)))[1]  # SIOCGIFFLAGS
        if not flags & 1:  # IFF_UP
            fcntl.ioctl(sock, 0x8914, request(flags | 1))  # SIOCSIFFLAGS


@dataclass(frozen=True)
class Call:
    """One model request without any of its content."""

    at: float
    actor: str
    protocol: str
    kind: str  # task | caller | metadata
    markers: tuple[str, ...]  # this actor's task tokens in the final user turn
    seen: tuple[str, ...]  # every registered token anywhere in the request
    shape: Shape  # roles, flags and counts of the request


def _text(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return '\n'.join(_text(item.get('text') if isinstance(item, dict) else item) for item in content)
    return ''


def _turn(body) -> str:
    """Text of the last user turn of an OpenAI chat, OpenAI responses or Anthropic messages request."""
    if not isinstance(body, dict):
        return ''
    for key in ('messages', 'input', 'contents'):
        value = body.get(key)
        if isinstance(value, str):
            return value
        if isinstance(value, list):
            for item in reversed(value):
                if isinstance(item, str):
                    return item
                if isinstance(item, dict) and item.get('role') == 'user':
                    return _text(item.get('content', item.get('parts')))
    return ''


@dataclass(frozen=True)
class Shape:
    """The structure of one request: roles, flags and counts, never text."""

    roles: tuple[str, ...]  # role or type of each message or input item, in order, at most LIMIT
    title_in: tuple[str, ...]  # roles whose text starts with an instruction to name or summarize
    anchor: bool  # the daemon's request anchor is in the final user turn
    markers: int  # this actor's task tokens in the final user turn
    tools: bool  # the request offers tools or functions
    stream: bool
    limit: bool  # a maximum-token field is present
    predecessor: str  # none | held | closed: the request of this actor the rig held before


UNKNOWN = Shape(roles=(), title_in=(), anchor=False, markers=0, tools=False, stream=False, limit=False, predecessor='unknown')

def _closed(connection) -> bool:
    """True once the peer of a held request closed its side, which is what a provider retry leaves behind."""
    try:
        if not select.select([connection], [], [], 0)[0]:
            return False
        return connection.recv(1, socket.MSG_PEEK) == b''
    except (OSError, ValueError):
        return True


def _turns(body) -> list[tuple[str, str]]:
    """``(role, text)`` of the messages or input items of a request, in order, at most LIMIT."""
    items = []
    if isinstance(body, dict):
        for key in ('messages', 'input', 'contents'):
            value = body.get(key)
            if isinstance(value, list):
                items += [item for item in value if isinstance(item, dict)]
    return [(str(item.get('role') or item.get('type') or '?'), _text(item.get('content', item.get('text'))))
            for item in items[:LIMIT]]


def _shape(exchange, markers: int, predecessor: str) -> Shape:
    body = exchange.body if isinstance(exchange.body, dict) else {}
    turns = _turns(body)
    return Shape(roles=tuple(role for role, _ in turns),
                 title_in=tuple(role for role, text in turns if TITLE.match(text)),
                 anchor=ANCHOR in exchange.turn, markers=markers,
                 tools=any(key in body for key in ('tools', 'functions', 'tool_choice', 'tools_choice')),
                 stream=body.get('stream') is True,
                 limit=any(key in body for key in ('max_tokens', 'max_output_tokens', 'maxTokens', 'maxOutputTokens')),
                 predecessor=predecessor)


class Exchange:
    """One request as a protocol handler sees it."""

    def __init__(self, loop, handler, actor: str, protocol: str, path: str, raw: str):
        self.loop, self.actor, self.protocol, self.path, self.raw = loop, actor, protocol, path, raw
        self.connection, self.wfile = handler.connection, handler.wfile
        try:
            self.body = json.loads(raw) if raw else None
        except ValueError:
            self.body = None
        self.turn = _turn(self.body)
        self.context = raw
        self._handler, self._open, self.kind = handler, False, 'metadata'

    @property
    def anchor(self) -> bool:
        """The daemon's request anchor sits in the final user turn."""
        return ANCHOR in self.turn

    @property
    def title_in(self) -> tuple[str, ...]:
        """Roles whose text starts with the provider's instruction to name or summarize the conversation."""
        return tuple(role for role, text in _turns(self.body) if TITLE.match(text))

    @property
    def tools(self) -> bool:
        """The request offers tools or functions, as a task does and a side request does not."""
        body = self.body if isinstance(self.body, dict) else {}
        return any(key in body for key in ('tools', 'functions', 'tool_choice', 'tools_choice'))

    def task(self) -> bool:
        return self.kind == 'task'

    def wait(self) -> bool:
        """Block while the rig holds this task; False once the client aborted the stream."""
        return self.loop.gate(self)

    def send(self, data: str, event: str | None = None) -> None:
        """Write and flush one SSE frame."""
        frame = (f'event: {event}\n' if event is not None else '') + f'data: {data}\n\n'
        stream = self.open()
        stream.write(frame.encode())
        stream.flush()

    def open(self, content_type: str = 'text/event-stream'):
        if not self._open:
            self._handler.send_response(200)
            self._handler.send_header('Content-Type', content_type)
            self._handler.end_headers()
            self._open = True
        return self.wfile

    def instructions(self) -> str:
        """Text addressed to the model outside the user turns: system or developer messages, top-level instructions."""
        parts = []
        if isinstance(self.body, dict):
            for key in ('system', 'instructions'):
                parts.append(_text(self.body.get(key)))
            for key in ('messages', 'input', 'contents'):
                parts += [_text(item.get('content')) for item in self.body.get(key) or [] if isinstance(item, dict)
                          and item.get('role') in ('system', 'developer')]
        return '\n'.join(part for part in parts if part)

    def answer(self, text: str = REPLY) -> None:
        self.loop.handlers[self.protocol].answer(self, text)

    def complete(self, text: str = REPLY) -> None:
        """Answer an unstreamed chat completion, as a provider's side request expects."""
        payload = json.dumps(dict(id='local', object='chat.completion', created=int(time.time()), model='fixture',
                                  choices=[dict(index=0, message=dict(role='assistant', content=text), finish_reason='stop')],
                                  usage=dict(prompt_tokens=1, completion_tokens=1, total_tokens=2))).encode()
        stream = self.open('application/json')
        stream.write(payload)
        stream.flush()


class Completions:
    """OpenAI chat.completions streaming, as OMP and Pi both call it."""

    def __call__(self, exchange: Exchange) -> bool:
        if not isinstance(exchange.body, dict):
            raise ValueError('completion request is not a JSON object')
        if exchange.task() and not exchange.wait():
            return False
        if exchange.body.get('stream') is True:
            options = exchange.body.get('stream_options')
            exchange.usage = isinstance(options, dict) and options.get('include_usage') is True
            exchange.answer()  # a streamed turn
        else:
            exchange.complete()  # an unstreamed side request, such as a title
        return True

    @staticmethod
    def answer(exchange: Exchange, text: str) -> None:
        chunk = dict(id='local', object='chat.completion.chunk', created=int(time.time()), model='fixture')
        for delta, finish in [({'role': 'assistant'}, None), ({'content': text}, None), ({}, 'stop')]:
            exchange.send(json.dumps(dict(chunk, choices=[dict(index=0, delta=delta, finish_reason=finish)])))
        if exchange.usage:  # OpenAI's optional final chunk: no choices, the token usage
            exchange.send(json.dumps(dict(chunk, choices=[], usage=dict(prompt_tokens=1, completion_tokens=3, total_tokens=4))))
        exchange.send('[DONE]')


class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_GET(self):
        self.do_POST()

    def do_POST(self):
        server = self.server
        raw = self.rfile.read(int(self.headers.get('Content-Length') or 0)).decode('utf-8', 'replace')
        parts = self.path.split('/', 2) + ['', '']
        _, actor, path = parts[:3]
        try:
            body = json.loads(raw) if raw else None
        except ValueError:
            body = None
        plain = path.split('?', 1)[0].split('#', 1)[0].rstrip('/')  # a query such as ?beta=true is not part of the route
        protocol = server.protocol_of(actor, plain)
        route = server.json_route(protocol, plain, body)
        if route is not None:
            payload = json.dumps(route).encode()
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
            return
        with server.lock:
            handler = server.handlers.get(protocol)
        if handler is None or not plain.endswith(MODEL_ROUTES):
            server.other_routes += 1  # a catalog or auxiliary route, or an unknown protocol: not a model turn
            self.send_error(404)
            return
        exchange = Exchange(server, self, actor, protocol, path, raw)
        exchange.kind = server.record(exchange)
        try:
            handler(exchange)
        except (BrokenPipeError, ConnectionResetError):
            server.aborted += 1  # the provider closed a cancelled stream
        except Exception:
            server.failed += 1  # counted only: a body is never reported
            if not exchange._open:
                self.send_error(500)


class Loopback(http.server.ThreadingHTTPServer):
    """Serves every actor and protocol on one port and keeps the sanitized history."""

    daemon_threads = True

    def __init__(self):
        loopback_up()
        super().__init__(('127.0.0.1', 0), Handler)
        self.lock = threading.Lock()
        self.calls: list[Call] = []
        self.expected: dict[str, set[str]] = {}  # token -> the actors it is a task for
        self.protocols: dict[str, str] = {}  # actor -> protocol its fixture declared
        self.release = threading.Event()
        self.release.set()
        self.cancelling = False
        self.disconnected = threading.Event()
        self.other_routes = self.aborted = self.failed = 0
        self.handlers = {COMPLETIONS: Completions()}
        self.routes = None  # Models' json_route
        self.rules = {}  # actor -> synthetic(exchange): the provider's own title or summary requests
        self.held = {}  # actor -> the request the rig is holding now
        threading.Thread(target=self.serve_forever, kwargs={'poll_interval': .05}, daemon=True).start()

    @property
    def base(self) -> str:
        return f'http://127.0.0.1:{self.server_port}'

    def url(self, actor: str) -> str:
        """The actor base a fixture points its provider at; the provider appends its route."""
        return f'{self.base}/{actor}'

    def install(self, module) -> None:
        """Add the protocols and JSON routes of Models' module; the built-in protocol stays."""
        with self.lock:
            for protocol, handler in module.HANDLERS.items():
                self.handlers.setdefault(protocol, handler)
            self.routes = module.json_route

    def declare(self, actor: str, protocol: str) -> None:
        """The protocol ``config()`` chose for this actor."""
        with self.lock:
            self.protocols[actor] = protocol

    def protocol_of(self, actor: str, path: str) -> str:
        with self.lock:
            declared = self.protocols.get(actor)
        for suffix, protocol in ROUTES:
            if path.endswith(suffix):
                return protocol
        return declared or COMPLETIONS

    def rule(self, actor: str, synthetic) -> None:
        """Requests of ``actor`` that ``synthetic(exchange)`` accepts are recorded as metadata, whatever token they quote."""
        with self.lock:
            self.rules[actor] = synthetic

    def json_route(self, protocol: str, path: str, body):
        routes = self.routes
        return routes(protocol, path, body) if routes is not None else None

    def expect(self, actor: str, *tokens: str) -> None:
        """Register task tokens before they are dispatched, so a request can be classified."""
        with self.lock:
            for token in tokens:
                self.expected.setdefault(token, set()).add(actor)  # a broadcast token may name several targets

    def history(self, actor: str | None = None, kind: str | None = None) -> tuple[Call, ...]:
        with self.lock:
            return tuple(call for call in self.calls if actor in (None, call.actor) and kind in (None, call.kind))

    def record(self, exchange: Exchange) -> str:
        """Classify and record one request; a diagnostic fault never breaks the model answer."""
        try:
            return self._record(exchange)
        except Exception:
            with self.lock:
                self.failed += 1
                self.calls.append(Call(time.monotonic(), exchange.actor, exchange.protocol, 'metadata', (), (), UNKNOWN))
            return 'metadata'

    def _record(self, exchange: Exchange) -> str:
        """Classify and record one request; only names, kinds and registered tokens are kept."""
        with self.lock:
            seen = tuple(sorted(token for token in self.expected if token in exchange.raw))
            # Only the final user turn names this request's task; earlier turns are the session's own history.
            mine = tuple(sorted(token for token in seen if exchange.actor in self.expected[token] and token in exchange.turn))
            rule = self.rules.get(exchange.actor)
            if mine and rule is not None and rule(exchange):
                mine = ()  # the provider's own request about the task (a title, a summary), never the task
            kind = 'task' if mine else 'caller' if REPLY in exchange.raw else 'metadata'
            held = self.held.get(exchange.actor)
            predecessor = 'none' if held is None else 'closed' if _closed(held.connection) else 'held'
            self.calls.append(Call(time.monotonic(), exchange.actor, exchange.protocol, kind, mine, seen,
                                   _shape(exchange, len(mine), predecessor)))
        return kind

    def gate(self, exchange: Exchange) -> bool:
        with self.lock:
            cancelling = self.cancelling
            self.held[exchange.actor] = exchange
        try:
            if not cancelling:
                return self.release.wait(HELD_S)
            # The rig cancelled the job: the provider itself must close its HTTP stream.
            if select.select([exchange.connection], [], [], 10)[0]:
                try:
                    assert not exchange.connection.recv(1)
                except ConnectionResetError:
                    pass  # An aborted HTTP stream may send RST rather than FIN.
                self.disconnected.set()
            return False
        finally:
            with self.lock:
                if self.held.get(exchange.actor) is exchange:
                    del self.held[exchange.actor]

    def counts(self) -> dict:
        with self.lock:
            return dict(requests=len(self.calls), other_routes=self.other_routes, aborted=self.aborted, failed=self.failed)
