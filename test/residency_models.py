"""Loopback model answers and private launch homes for the multi-provider residency smokes.

Codex (``codex app-server``) and Claude Code (``-p --input-format stream-json``) run for real
against the local server of ``residency_loopback`` inside the smoke's isolated namespace.
OpenCode reaches the same server over the loopback's built-in ``openai-completions`` stream.
Nothing here contacts an external API or reads a credential.

``HANDLERS`` frames one wire format each. The loopback hands a request to its handler as an
exchange carrying ``actor``, ``protocol``, ``path``, ``body`` (dict or None), ``turn`` (the final
user turn), ``context`` (the whole conversation), ``task()``, ``kind``, ``wait()`` (False once the
client left) and ``send(data, event=None)`` (one flushed SSE frame)::

    HANDLERS[protocol](exchange)   # False when the client left; otherwise exactly one answer

Only a dispatched task waits for the smoke to release it. A request a provider makes on its own
(a title, a summary, a token count) may repeat the task's text in earlier turns, so an anchor
counts only when it sits in the final user turn. Such requests are answered at once with a text
that no receipt may carry.

``config`` and ``files`` describe the private home a provider needs to reach the loopback;
``plant`` places those files where a built launch command keeps the provider's state.
"""
from __future__ import annotations

import itertools
import json
import re
import shlex
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlparse

REPLY = 'local confirmation'  # answer to a dispatched task: the only text a receipt may carry
NOTE = 'local metadata'  # answer to a request a provider makes on its own
ANCHOR = re.compile(r'CCB_REQ_ID\s*:\s*`?([A-Za-z0-9][A-Za-z0-9_-]{0,79})`?')
PROTOCOLS = {'codex': 'openai-responses', 'claude': 'anthropic-messages', 'opencode': 'openai-completions'}
MODELS = {'codex': 'fixture-model', 'claude': 'fixture', 'opencode': 'fixture-model'}
# The variable naming the directory a launcher keeps the provider's config in, and the file there.
_HOMES = {'codex': ('CODEX_HOME', 'config.toml'), 'claude': ('CLAUDE_CONFIG_DIR', 'settings.json'),
          'opencode': ('XDG_CONFIG_HOME', 'opencode/opencode.json')}
# Keep Claude Code on the task alone: no update, telemetry, error-report or memory traffic.
_CLAUDE_QUIET = {'CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC': '1', 'CLAUDE_CODE_DISABLE_AUTO_MEMORY': '1',
                 'DISABLE_TELEMETRY': '1', 'DISABLE_ERROR_REPORTING': '1', 'DISABLE_AUTOUPDATER': '1'}
_CODEX_ROUTE = 'model_provider = "fixture"\nmodel = "fixture-model"'
_CODEX_PROVIDER = ('[model_providers.fixture]\nname = "Fixture"\nbase_url = "{base}"\nwire_api = "responses"\n'
                   'request_max_retries = 0\nstream_max_retries = 0')
_OPENCODE_AGENT = {'build': {'permission': {'*': 'ask', 'read': 'allow', 'glob': 'allow', 'grep': 'allow',
                                            'list': 'allow', 'todowrite': 'allow'}}}
_TERMINAL = {'openai-responses': 'response.completed', 'anthropic-messages': 'message_stop'}
_ids = itertools.count(1)


def is_task(turn: str | None) -> bool:
    """The dispatch anchor sits in this user turn."""
    return 'CCB_REQ_ID:' in (turn or '')


def anchors(text: str | None) -> tuple[str, ...]:
    """Every ``CCB_REQ_ID`` a conversation text carries, in order."""
    return tuple(match.group(1) for match in ANCHOR.finditer(text or ''))


def _text(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return ''.join(str(block.get('text') or '') for block in content if isinstance(block, dict))
    return ''


def _deltas(text: str) -> list[str]:
    return re.findall(r'\S+\s*', text)


class Handler:
    """One wire format: wait for a dispatched task, then stream exactly one complete answer."""

    def __call__(self, exchange) -> bool:
        task = exchange.task() or (getattr(exchange, 'kind', None) != 'caller' and is_task(exchange.turn))
        if task and not exchange.wait():
            return False
        self.answer(exchange, REPLY if task else NOTE)
        return True

    def answer(self, exchange, text: str) -> None:
        """Stream one complete assistant answer and end the response."""
        raise NotImplementedError

    def turns(self, body) -> list[tuple[str, str]]:
        """``(role, text)`` of every conversation turn of a request body, in order."""
        raise NotImplementedError


class Responses(Handler):
    """OpenAI Responses API stream; codex app-server ends a turn on ``response.completed``."""

    def answer(self, exchange, text: str) -> None:
        key = next(_ids)
        model = str((exchange.body or {}).get('model') or MODELS['codex'])
        item = {'type': 'message', 'id': f'msg_{key}', 'role': 'assistant', 'status': 'completed',
                'content': [{'type': 'output_text', 'text': text, 'annotations': []}]}
        response = {'id': f'resp_{key}', 'object': 'response', 'model': model, 'status': 'completed',
                    'output': [item], 'usage': {'input_tokens': 10, 'output_tokens': 5, 'total_tokens': 15}}
        part = {'item_id': item['id'], 'output_index': 0, 'content_index': 0}
        send = exchange.send
        send(json.dumps({'type': 'response.created',
                         'response': dict(response, status='in_progress', output=[])}), 'response.created')
        send(json.dumps({'type': 'response.output_item.added', 'output_index': 0,
                         'item': dict(item, status='in_progress', content=[])}), 'response.output_item.added')
        send(json.dumps({'type': 'response.content_part.added', **part,
                         'part': {'type': 'output_text', 'text': '', 'annotations': []}}), 'response.content_part.added')
        for delta in _deltas(text):
            send(json.dumps({'type': 'response.output_text.delta', **part, 'delta': delta}), 'response.output_text.delta')
        send(json.dumps({'type': 'response.output_text.done', **part, 'text': text}), 'response.output_text.done')
        send(json.dumps({'type': 'response.output_item.done', 'output_index': 0, 'item': item}), 'response.output_item.done')
        send(json.dumps({'type': 'response.completed', 'response': response}), 'response.completed')

    def turns(self, body) -> list[tuple[str, str]]:
        items = (body or {}).get('input')
        if isinstance(items, str):
            items = [{'type': 'message', 'role': 'user', 'content': items}]
        return [(str(item.get('role', '')), _text(item.get('content'))) for item in items or []
                if isinstance(item, dict) and item.get('type') == 'message']


class Messages(Handler):
    """Anthropic Messages API stream: ``message_start`` through ``message_stop``."""

    def answer(self, exchange, text: str) -> None:
        model = str((exchange.body or {}).get('model') or MODELS['claude'])
        message = {'id': f'msg_{next(_ids)}', 'type': 'message', 'role': 'assistant', 'model': model,
                   'content': [{'type': 'text', 'text': text}], 'stop_reason': 'end_turn', 'stop_sequence': None,
                   'usage': {'input_tokens': 10, 'output_tokens': 5}}
        for name, data in [
            ('message_start', {'type': 'message_start', 'message': dict(message, content=[], stop_reason=None)}),
            ('content_block_start', {'type': 'content_block_start', 'index': 0,
                                     'content_block': {'type': 'text', 'text': ''}}),
            *[('content_block_delta', {'type': 'content_block_delta', 'index': 0,
                                       'delta': {'type': 'text_delta', 'text': delta}}) for delta in _deltas(text)],
            ('content_block_stop', {'type': 'content_block_stop', 'index': 0}),
            ('message_delta', {'type': 'message_delta', 'delta': {'stop_reason': 'end_turn', 'stop_sequence': None},
                               'usage': {'output_tokens': 5}}),
            ('message_stop', {'type': 'message_stop'}),
        ]:
            exchange.send(json.dumps(data), name)

    def turns(self, body) -> list[tuple[str, str]]:
        return [(str(message.get('role', '')), _text(message.get('content')))
                for message in (body or {}).get('messages') or [] if isinstance(message, dict)]


HANDLERS = {'openai-responses': Responses(), 'anthropic-messages': Messages()}


def json_route(protocol: str, route: str, body=None) -> dict | None:
    """The JSON body of a route beside the stream, or None when the request is a model turn.

    ``route`` is the path after ``/<actor>/``. ``count_tokens`` is Claude Code's context measure
    and ``models`` the catalog a provider may refresh; neither carries a conversation.
    """
    last = route.rstrip('/').rsplit('/', 1)[-1]
    if protocol == 'anthropic-messages' and last == 'count_tokens':
        return {'input_tokens': 10}
    if last == 'models':
        return {'object': 'list', 'data': [{'id': model, 'object': 'model', 'owned_by': 'fixture'}
                                           for model in sorted(set(MODELS.values()))]}
    return None


def route(actor: str, url: str) -> str:
    """The actor's base URL without the API suffix: the server plus ``/<actor>`` unless the URL names it."""
    base = url.rstrip('/')
    if urlparse(base).path in ('', '/'):
        base += '/' + actor
    return base[:-3] if base.endswith('/v1') else base


def config(provider: str, actor: str, url: str) -> dict:
    """How one actor's ``provider`` reaches the loopback: the environment for ``agents.<name>.env``,
    extra startup arguments and the wire protocol. ``url`` is the actor's base,
    ``http://127.0.0.1:<port>/<actor>``, with or without the API suffix. Nothing is read or written."""
    if provider not in PROTOCOLS:
        raise ValueError(f'no loopback route for provider {provider!r}')
    env = {}
    if provider == 'claude':
        # The Anthropic SDK appends /v1/messages itself. The key is synthetic and never checked.
        env = dict(_CLAUDE_QUIET, ANTHROPIC_BASE_URL=route(actor, url), ANTHROPIC_API_KEY='local')
    return {'env': env, 'startup_args': (), 'protocol': PROTOCOLS[provider]}


def codex_config(base: str, managed: str = '') -> str:
    """``config.toml`` routing every model call to ``base``.

    Retries stay off so that a refused stream is reported, never silently repeated. Given the
    config CCB wrote, everything in it (project trust, feature flags) is kept; only its model
    route is replaced.
    """
    provider = _CODEX_PROVIDER.format(base=base)
    if not managed.strip():
        return f'check_for_update_on_startup = false\n{_CODEX_ROUTE}\n\n{provider}\n'
    scalars, tables, table = [], [], None
    for line in managed.splitlines():
        if line.lstrip().startswith('['):
            tables.append(table := [line])
        elif table is None:
            if not re.match(r'\s*(model|model_provider)\s*=', line):
                scalars.append(line)
        else:
            table.append(line)
    kept = [lines for lines in tables if not lines[0].lstrip().lstrip('[').startswith('model_providers.')]
    blocks = ['\n'.join(lines).strip() for lines in ([*scalars, *_CODEX_ROUTE.splitlines()], *kept, provider.splitlines())]
    return '\n\n'.join(block for block in blocks if block) + '\n'


def opencode_config(base: str) -> dict:
    """One loopback model and the ask-first ``build`` profile the residency driver insists on.

    Nothing is allowed that an unattended worker could run on its own; there is no ``auto`` agent.
    """
    model = MODELS['opencode']
    return {'autoupdate': False,
            'provider': {'fixture': {'npm': '@ai-sdk/openai-compatible',
                                     'options': {'baseURL': base, 'apiKey': 'local'},
                                     'models': {model: {'name': 'Fixture'}}}},
            'model': 'fixture/' + model,
            'agent': _OPENCODE_AGENT}


def files(provider: str, actor: str, url: str, home: Path) -> dict[str, str]:
    """The provider's loopback home as paths relative to its private ``home`` and their text.

    Nothing is read or written. The real launchers keep Claude's and OpenCode's state beside
    ``home`` rather than under it; ``plant`` follows the variables they export.
    """
    settings = config(provider, actor, url)
    base = route(actor, url) + '/v1'
    if provider == 'codex':
        return {'config.toml': codex_config(base)}
    if provider == 'claude':
        return {'.claude/settings.json': json.dumps({'env': settings['env']}, indent=2) + '\n'}
    return {'.config/opencode/opencode.json': json.dumps(opencode_config(base), indent=2) + '\n'}


def exports_of(command: str) -> dict[str, str]:
    """The environment the leading ``export``/``unset`` statements of a launch command leave.

    A later statement wins, as in the shell. Everything from the first other statement on is the
    command itself and is not looked at.
    """
    lexer = shlex.shlex(command, posix=True, punctuation_chars=';')
    lexer.whitespace_split = True
    exports, words = {}, []
    for token in itertools.chain(lexer, [';']):
        if token != ';':
            words.append(token)
        elif words[:1] == ['export']:
            exports.update(word.partition('=')[::2] for word in words[1:])
            words = []
        elif words[:1] == ['unset']:
            for name in words[1:]:
                exports.pop(name, None)
            words = []
        elif words:
            break
    return exports


def plant(provider: str, actor: str, url: str, start_cmd: str) -> dict[Path, str]:
    """``files()`` placed where a built launch command keeps the provider's state, as target -> text.

    Read-only. Run it after ``build_start_cmd``, which rewrites what it manages, and before the
    pane starts. The provider's own variable decides the directory; without it a file takes its
    default place under ``HOME``. Codex keeps the managed ``config.toml`` it merges into.
    """
    variable, name = _HOMES[provider]
    exports = exports_of(start_cmd)
    root = exports.get(variable) or exports.get('HOME')
    placed = {}
    for relative, text in files(provider, actor, url, Path(root or '.')).items():
        target = Path(root or '.') / (name if variable in exports else relative)
        if provider == 'codex' and target.is_file():
            text = codex_config(route(actor, url) + '/v1', target.read_text(encoding='utf-8'))
        placed[target] = text
    return placed


def _selfcheck() -> str:
    """The pure parts and both streams through a recording exchange; no provider, socket or credential."""
    import tempfile
    import tomllib

    turn = 'CCB_REQ_ID: job-1\nping'
    bodies = {'openai-responses': {'model': 'fixture-model', 'input': [
                {'type': 'message', 'role': 'user', 'content': [{'type': 'input_text', 'text': turn}]}]},
              'anthropic-messages': {'model': 'fixture', 'messages': [{'role': 'user', 'content': turn}]}}
    for protocol, handler in HANDLERS.items():
        assert [text for role, text in handler.turns(bodies[protocol]) if role == 'user'] == [turn]
        assert anchors(turn) == ('job-1',)
        # kind, the rig's verdict, the final user turn, whether the client left, whether it waits, the answer owed
        for kind, verdict, final, left, held, answer in (
                ('task', True, turn, False, True, REPLY), ('metadata', False, '', False, False, NOTE),
                ('caller', False, turn, False, False, NOTE), ('metadata', False, turn, False, True, REPLY),
                ('task', True, turn, True, True, None)):
            frames, waits = [], []
            exchange = SimpleNamespace(body=bodies[protocol], turn=final, kind=kind, task=lambda: verdict,
                                       wait=lambda: waits.append(1) or not left,
                                       send=lambda data, event=None: frames.append((event, data)))
            assert handler(exchange) is (not left) and len(waits) == int(held), (protocol, kind, verdict)
            if answer is None:
                assert not frames
                continue
            streamed = ''.join(data for _, data in frames)
            assert frames[-1][0] == _TERMINAL[protocol], protocol
            assert all(json.loads(data) for _, data in frames), protocol
            assert all(piece in streamed for piece in _deltas(answer)), (protocol, kind)

    url = 'http://127.0.0.1:1/beta'
    for provider in PROTOCOLS:
        assert config(provider, 'beta', url) == config(provider, 'beta', url + '/v1/')
        assert config(provider, 'beta', 'http://127.0.0.1:1')['protocol'] == PROTOCOLS[provider]
        assert not any(Path(name).is_absolute() for name in files(provider, 'beta', url, Path('/nowhere')))
    assert config('claude', 'beta', url)['env']['ANTHROPIC_BASE_URL'] == url
    codex = tomllib.loads(files('codex', 'beta', url, Path())['config.toml'])
    assert codex['model_provider'] == 'fixture' and codex['model_providers']['fixture']['base_url'] == url + '/v1'
    managed = ('check_for_update_on_startup = false\n\n[features]\nexternal_migration = false\n\n'
               '[projects."/p"]\ntrust_level = "trusted"\n\n[model_providers.openai]\nname = "OpenAI"\n')
    merged = tomllib.loads(codex_config(url + '/v1', managed))
    assert merged == dict(codex, check_for_update_on_startup=False, features={'external_migration': False},
                          projects={'/p': {'trust_level': 'trusted'}}), merged
    assert json_route('anthropic-messages', 'v1/messages/count_tokens', {}) == {'input_tokens': 10}
    assert json_route('openai-responses', 'v1/models') and json_route('openai-responses', 'v1/responses', {}) is None
    assert exports_of("export A=1 HOME='/s/home'; unset B; export XDG_CONFIG_HOME=/s/config; exec python -I s.py l s '{}' < /dev/null") == {
        'A': '1', 'HOME': '/s/home', 'XDG_CONFIG_HOME': '/s/config'}
    assert exports_of('omp --model fixture') == {}
    with tempfile.TemporaryDirectory() as tmp:
        (Path(tmp) / 'config').mkdir()
        (Path(tmp) / 'config' / 'config.toml').write_text(managed)
        placed = plant('codex', 'beta', url, f'export CODEX_HOME={tmp}/config; exec codex')
        assert set(placed) == {Path(tmp) / 'config' / 'config.toml'} and tomllib.loads(placed.popitem()[1]) == merged
        assert set(plant('opencode', 'beta', url, f'export HOME={tmp}/h; exec opencode')) == {
            Path(tmp) / 'h' / '.config' / 'opencode' / 'opencode.json'}
    return 'ok: ' + ', '.join(HANDLERS)


if __name__ == '__main__':
    print(_selfcheck())
