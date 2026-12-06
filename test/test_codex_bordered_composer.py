"""Replay Codex 0.174.0 captures from tmux without a terminal palette."""
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from provider_execution.draft_guard import allow_submission_send
from provider_execution.draft_observation import inspect_screen


CAPTURE = json.loads((Path(__file__).parent / 'fixtures/composer/codex-bordered-01740.json').read_text())


def observe(screen):
    return inspect_screen('codex', screen, binding='pane')


def test_native_bordered_placeholder_releases_guard():
    backend = SimpleNamespace(capture_composer=lambda _: {**CAPTURE, 'binding': 'pane'})
    state = {'draft_guard_enabled': True, 'backend': backend, 'pane_id': '%1'}
    assert allow_submission_send('codex', state)
    assert state['draft_guard_pending'] is False


@pytest.mark.parametrize('status_rows', [
    ['  custom-model default · /test/project ·', '  CCB_REQ_ID: job_test next task'],
    ['  custom-model default · /test/workspace-', '  continuation/project'],
    ['  custom-model default · /test/workspace-',
     '  continuation/project · CCB_REQ_ID: job_test CCB_TEST_MARKER', '  smoke first'],
])
def test_bordered_status_can_wrap_before_native_shortcut_hint(status_rows):
    rows = CAPTURE['text'].splitlines()
    footer = CAPTURE['cursor_y'] + 2
    rows[footer:footer] = status_rows
    assert observe({**CAPTURE, 'text': '\n'.join(rows)}).state == 'empty'
    rows[-1] = '  Press Enter to confirm'
    assert observe({**CAPTURE, 'text': '\n'.join(rows)}).state == 'unknown'


@pytest.mark.parametrize('change', ['draft', 'attachment', 'menu', 'editor', 'cursor', 'unpaired', 'busy'])
def test_bordered_composer_protects_unqualified_input(change):
    rows = CAPTURE['text'].splitlines()
    cursor_y = CAPTURE['cursor_y']
    cursor_x = CAPTURE['cursor_x']
    if change == 'draft':
        rows[cursor_y] = '› unsent human text'
    elif change == 'attachment':
        rows.insert(cursor_y, '  [Image #1]')
        cursor_y += 1
    elif change == 'menu':
        rows.extend(['  Choose a setting', '  Enter to confirm'])
    elif change == 'editor':
        rows[-1] += ' NORMAL'
    elif change == 'cursor':
        cursor_x += 1
    elif change == 'unpaired':
        rows[cursor_y - 1] = '──'
    elif change == 'busy':
        rows.insert(0, '• Working (5s • esc to interrupt)')
        cursor_y += 1
    assert observe({'text': '\n'.join(rows), 'cursor_y': cursor_y, 'cursor_x': cursor_x}).state == 'unknown'
