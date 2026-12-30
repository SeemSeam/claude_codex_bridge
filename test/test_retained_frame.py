from __future__ import annotations

import pytest

from terminal_runtime.retained_frame import frame_rows, repaint


def test_repaint_places_unicode_and_native_colors_without_scrolling():
    frame = {'cols': 20, 'rows': 3, 'screen': '\x1b[38;2;75;15;120m前台\x1b[0m\n\nlast\n'}

    assert repaint(frame) == ('\x1b[0m\x1b[2J\x1b[1;1H\x1b[38;2;75;15;120m前台\x1b[0m'
                              '\x1b[3;1Hlast\x1b[0m')


def test_repaint_clips_a_smaller_pane_and_carries_color_to_the_next_row():
    frame = {'cols': 8, 'rows': 3, 'screen': 'A界B\x1b[32mC\n12345\nunused\n'}

    assert repaint(frame, size=(2, 2)) == (
        '\x1b[0m\x1b[2J\x1b[?7l\x1b[1;1HA\x1b[32m\x1b[2;1H12\x1b[0m\x1b[?7h'
    )


@pytest.mark.parametrize('screen', ['\x1b]12;blue\a\n', '\x1b[3J\n', 'hello\r\n', 'missing delimiter'])
def test_frame_rejects_control_sequences_and_incomplete_capture(screen):
    with pytest.raises(ValueError):
        frame_rows({'cols': 20, 'rows': 1, 'screen': screen})
