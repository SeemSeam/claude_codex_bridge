import pytest
from provider_execution.draft_observation import inspect_screen


def observe(*, x=2, placeholder='\x1b[2mAsk Codex to do anything\x1b[0m',
            tail='Goal stalled (/goal resume) · ⚠ 3 · f2', wrap='  continuation', border=62):
    rows = [''] * 41 + ['─' * 62, '\x1b[1m›\x1b[0m ' + placeholder, '─' * border,
                       '  model high · ~/work · status', wrap, '  ← for agents         ' + tail]
    return inspect_screen('codex', dict(cursor_x=x, cursor_y=42, text='\n'.join(rows)), binding='pane')


def test_paused_goal_with_wrapped_status_is_empty():
    assert observe().state == 'empty'
    assert observe(tail='Goal paused (/goal resume)').state == 'empty'


@pytest.mark.parametrize('change', [dict(x=3), dict(placeholder='x'), dict(placeholder='Ask Codex to do anything'),
                                    dict(tail='enter select · esc back'), dict(wrap='  NORMAL'), dict(border=60)])
def test_goal_status_does_not_clear_unknown_input(change):
    assert observe(**change).state != 'empty'


@pytest.mark.parametrize('tail', ['⚠ 3 warnings · f2 to view', '⚠ 3 · f2', ''])
def test_wrapped_status_without_goal(tail):
    assert observe(tail=tail).state == 'empty'
    for change in (dict(wrap='unknown'), dict(wrap=''), dict(wrap='  continuation\n  extra'),
                   dict(x=3), dict(placeholder='Ask Codex to do anything'), dict(border=60)):
        assert observe(tail=tail, **change).state != 'empty'
