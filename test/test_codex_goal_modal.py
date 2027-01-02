"""The paused-goal question a waking Codex draws in place of its composer."""
from __future__ import annotations

from types import SimpleNamespace as NS
from uuid import uuid4

import pytest

from provider_backends.residency import codex_modal, frontend_pane
from provider_backends.residency.native_pane import NativeConflict

WIDTH, ROWS = 62, 47
SID = str(uuid4())
COMPOSER = ('─' * WIDTH, '\x1b[39m›\x1b[0m \x1b[2mAsk Codex to do anything\x1b[0m', '─' * WIDTH,
            '  gpt-5.4 \x1b[2m·\x1b[0m 100% context left', '  ? for shortcuts')


def _option(text, *, selected, inverse, width=WIDTH):
    body = ('  › ' if selected else '    ') + text
    if len(body) > width:
        body = body[:width]  # a narrower pane clips the option at its edge
    if not inverse:
        return body
    if selected:
        return body[:2] + '\x1b[1;7m' + body[2:] + '\x1b[1m  \x1b[0m'
    return body[:21] + '\x1b[2m' + body[21:] + '\x1b[0m'


def _screen(rows, cursor):
    return dict(text='\n'.join(rows) + '\n', cursor_x=cursor[0], cursor_y=cursor[1],
                binding='sock:%2:100', blocked=False)


def question(*, selected=1, cursor=(60, 36), inverse=True, edge=' 同', above='', width=WIDTH):
    """The live 62 column layout: the transcript quotes the dialog, the list sits at the cursor row."""
    rows = [''] * ROWS
    rows[9], rows[10] = '• a message quoting the dialog', '\x1b[1m' + codex_modal.TITLE + '\x1b[0m'
    rows[11] = '    ' + codex_modal.OPTIONS[0]
    rows[12] = '    ' + codex_modal.OPTIONS[1] + edge
    rows[13] = codex_modal.HINT
    rows[30] = '• later history'
    rows[42:47] = list(COMPOSER)
    rows[32] = above
    for index in (0, 1):
        rows[33 + index] = _option(codex_modal.OPTIONS[index], selected=selected == index + 1,
                                   inverse=inverse, width=width)
    rows[33 if selected == 2 else 34] += edge  # underlying content at the pane edge
    rows[36] = '    \x1b[1menter\x1b[0;2m select · \x1b[0;1mesc\x1b[0;2m back' + ' ' * 33 + '\x1b[0m'
    return _screen(rows, cursor)


def untranslated():
    """Any other native question: other words, other options, no known title, row or hint."""
    rows = [''] * ROWS
    rows[19] = '    继续已暂停的目标？'
    rows[20] = '  › 1. 继续   空闲时自动继续'
    rows[21] = '    2. 保持暂停  稍后用 /goal resume'
    rows[22] = '    回车确认 · esc 返回'
    return _screen(rows, (40, 22))


def ordinary(*, draft=''):
    """The quoted dialog in the transcript only; the composer holds the cursor."""
    rows = question()['text'].split('\n')[:ROWS]
    rows[33] = rows[34] = rows[36] = ''
    if draft:
        rows[43] = '› ' + draft
    return _screen(rows, (2 + len(draft), 43))


# Screens the composer probe cannot vouch for: the live question in a layout the
# diagnostic does not know, or any other untranslated question.
UNRECOGNIZED = [lambda: question(inverse=False), lambda: question(width=40), lambda: question(cursor=(60, 35)),
                lambda: question(cursor=(60, 13)), lambda: question(cursor=(60, ROWS)), untranslated]
UNRECOGNIZED_IDS = ['unhighlighted', 'clipped', 'cursor-above', 'cursor-on-quote', 'cursor-below', 'untranslated']


def pane(monkeypatch, screen, *, provider='codex', phase='waking', app_server=False, active=False, **status):
    binding = frontend_pane.FrontendPane.__new__(frontend_pane.FrontendPane)
    binding.runtime = NS(agent_name='alpha', provider=provider, tmux_socket_path='/sock', pane_id='%2')
    binding.launch = {'codex_native_app_server': app_server}
    binding.uses_pane_terminal = True
    binding.pane = lambda: (100, False, None, False)
    binding.frontend_ancestry = lambda terminal, root: [[terminal['child'], 5], [root, 6]]
    identity = dict(session_id=SID, session_path='/state/rollout.jsonl', leaf_id=SID, branch_generation=SID)
    binding.observe_session = lambda terminal: (identity, active, 9)
    terminal = dict(phase=phase, generation='gen-1', child=200, input_epoch=4, input_quiet=True,
                    pending_input=False, child_title=SID, human_input_supported=True, human_input_admitted=False)
    binding.terminal_status = lambda: {**terminal, **status}
    monkeypatch.setattr(frontend_pane, 'TmuxBackend', lambda **_: NS(capture_composer=lambda pane_id: screen))
    return binding, identity


@pytest.mark.parametrize('selected', [1, 2])
def test_live_narrow_question_is_awaiting_the_human(monkeypatch, selected):
    binding, identity = pane(monkeypatch, question(selected=selected))
    probe, ancestry = binding.native('interactive_probe')
    assert probe == dict(pid=200, runtime_instance_id='gen-1', **identity, activity_epoch=9, state='blocked',
                         reason='awaiting_user', ingress_ready=False, terminal_input_epoch=4, terminal_input_quiet=True)
    assert ancestry == [[200, 5], [100, 6]]


@pytest.mark.parametrize('screen', [lambda: question(), lambda: question(selected=2), *UNRECOGNIZED,
                                    lambda: ordinary(), lambda: ordinary(draft='finish the goal')],
                         ids=['question-1', 'question-2', *UNRECOGNIZED_IDS, 'composer', 'draft'])
def test_handoff_reads_the_identity_before_and_apart_from_the_screen(monkeypatch, screen):
    binding, identity = pane(monkeypatch, screen())
    monkeypatch.setattr(frontend_pane, 'TmuxBackend', lambda **_: pytest.fail('the handoff captured the screen'))
    monkeypatch.setattr(frontend_pane, 'inspect_screen', lambda *_, **__: pytest.fail('the handoff inspected the screen'))
    assert binding.handoff() == (dict(pid=200, runtime_instance_id='gen-1', **identity, activity_epoch=9,
                                      terminal_input_epoch=4, terminal_input_quiet=True, active=False,
                                      human_input_supported=True, human_input_admitted=False),
                                 [[200, 5], [100, 6]])


def test_handoff_reports_activity_and_the_relays_keyboard_apart_from_publication(monkeypatch):
    binding, _ = pane(monkeypatch, question(), active=True)
    assert binding.handoff()[0]['active'] is True
    binding, _ = pane(monkeypatch, question(), human_input_admitted=True, input_epoch=6, input_quiet=False)
    observed = binding.handoff()[0]
    assert observed['active'] is False and observed['human_input_supported'] is True
    assert observed['human_input_admitted'] is True
    assert observed['terminal_input_epoch'] == 6 and observed['terminal_input_quiet'] is False
    binding, _ = pane(monkeypatch, question(), human_input_supported=False)
    assert binding.handoff()[0]['human_input_supported'] is False


def test_pending_keys_do_not_hide_the_question_or_release_the_draft(monkeypatch):
    binding, _ = pane(monkeypatch, question(), pending_input=True, input_quiet=False)
    probe, _ = binding.native('interactive_probe')
    assert probe['reason'] == 'awaiting_user' and probe['ingress_ready'] is False
    assert probe['terminal_input_epoch'] == 4 and probe['terminal_input_quiet'] is False
    observed = binding.handoff()[0]
    assert observed['human_input_supported'] is True and observed['human_input_admitted'] is False
    assert observed['terminal_input_epoch'] == 4 and observed['terminal_input_quiet'] is False


def test_active_turn_cannot_establish_keyboard_admission(monkeypatch):
    binding, _ = pane(monkeypatch, question(), active=True)
    assert binding.native('interactive_probe')[0]['reason'] == 'native_busy'


def test_question_disappearing_between_captures_refuses_the_composer_not_the_handoff(monkeypatch):
    binding, _ = pane(monkeypatch, question())
    frames = iter([question(), ordinary()])
    monkeypatch.setattr(frontend_pane, 'TmuxBackend', lambda **_: NS(capture_composer=lambda _: next(frames)))
    with pytest.raises(NativeConflict, match='editor_unavailable'):
        binding.native('interactive_probe')
    assert binding.handoff()[0]['pid'] == 200


def test_title_row_may_precede_the_list_but_nothing_else_may(monkeypatch):
    assert codex_modal.awaiting_user(question(above=codex_modal.TITLE))
    binding, _ = pane(monkeypatch, question(above='• history directly above'))
    with pytest.raises(NativeConflict, match='editor_unavailable'):
        binding.native('interactive_probe')


def test_transcript_quote_over_an_ordinary_composer_keeps_the_composer_path(monkeypatch):
    screen = ordinary()
    assert not codex_modal.awaiting_user(screen)
    binding, identity = pane(monkeypatch, screen)
    probe, _ = binding.native('interactive_probe')
    assert probe == dict(pid=200, runtime_instance_id='gen-1', **identity, activity_epoch=9, state='idle',
                         reason='', ingress_ready=True, terminal_input_epoch=4, terminal_input_quiet=True)
    binding, _ = pane(monkeypatch, ordinary(draft='finish the goal'))
    assert binding.native('interactive_probe')[0]['reason'] == 'editor_draft'


@pytest.mark.parametrize('screen', UNRECOGNIZED, ids=UNRECOGNIZED_IDS)
def test_unrecognized_layouts_keep_the_composer_blocked(monkeypatch, screen):
    assert not codex_modal.awaiting_user(screen())
    binding, _ = pane(monkeypatch, screen())
    with pytest.raises(NativeConflict, match='editor_unavailable'):
        binding.native('interactive_probe')


def test_the_question_is_asked_only_of_a_waking_terminal_codex(monkeypatch):
    for variant in (dict(provider='claude'), dict(phase='resident'), dict(app_server=True)):
        binding, _ = pane(monkeypatch, question(), **variant)
        with pytest.raises(NativeConflict, match='editor_unavailable'):
            binding.native('interactive_probe')
    # Only the gated Codex route has a keyboard handoff at all.
    for variant in (dict(provider='claude'), dict(app_server=True)):
        with pytest.raises(NativeConflict, match='editor_unavailable'):
            pane(monkeypatch, question(), **variant)[0].handoff()


def test_identity_title_and_session_still_gate_the_question_and_the_handoff(monkeypatch):
    binding, _ = pane(monkeypatch, question())

    def mismatched(terminal):
        raise NativeConflict('editor_unavailable')

    binding.observe_session = mismatched
    with pytest.raises(NativeConflict, match='editor_unavailable'):
        binding.native('interactive_probe')
    with pytest.raises(NativeConflict, match='editor_unavailable'):
        binding.handoff()
    # A screen tmux cannot capture consistently blocks the composer; the handoff never reads it.
    binding, _ = pane(monkeypatch, {**question(), 'blocked': True})
    with pytest.raises(NativeConflict, match='editor_unavailable'):
        binding.native('interactive_probe')
    assert binding.handoff()[0]['pid'] == 200
