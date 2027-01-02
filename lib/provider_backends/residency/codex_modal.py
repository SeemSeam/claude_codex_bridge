"""The paused-goal question Codex 0.175.0 draws over a waking composer.

Only the live native list is recognized, from the current layout: both options
and the hint row are anchored at the terminal cursor, the highlighted option is
rendered in inverse video and a blank gap separates it from the hint. The same
words quoted in the transcript, a plain draft or any other layout never match,
so an unrecognized screen keeps failing closed as before. Nothing here reads
or answers the question: that stays with the human at the keyboard.
"""
from __future__ import annotations

from provider_execution.draft_observation import _styled_lines

# The 62 column live layout has no border and no title row. Text beyond an
# option belongs to the pane edge, not to the list.
TITLE = '    Resume paused goal?'
OPTIONS = ('1. Resume goal   Mark it active and continue when idle',
           '2. Leave paused  Keep it paused; use /goal resume later')
HINT = '    enter select · esc back'
_ARROW = '  › '
_PAD = '    '


def awaiting_user(screen: dict) -> bool:
    """Whether ``screen`` is the live paused-goal question, anchored at its cursor row."""
    styled = _styled_lines(screen['text'])
    lines = [''.join(char for char, _, _ in row) for row in styled]
    y = screen['cursor_y']
    if not 4 <= y < len(lines):
        return False
    options = [lines[y - 3], lines[y - 2]]
    above = lines[y - 4]
    return ((not above.strip() or above.startswith(TITLE)) and not lines[y - 1].strip()
            and all(_option(styled[y - 3 + i], options[i], i) for i in (0, 1))
            and sum(line.startswith(_ARROW) for line in options) == 1
            and lines[y].startswith(HINT) and not any(flag for _, _, flag in styled[y][:len(HINT)]))


def _option(cells, text, index: int) -> bool:
    end = len(_PAD) + len(OPTIONS[index])
    if text[:len(_PAD)] not in {_PAD, _ARROW} or text[len(_PAD):end] != OPTIONS[index]:
        return False
    flags = [flag for _, _, flag in cells]
    if not text.startswith(_ARROW):
        return not any(flags[:end])
    # The highlight covers the whole option and may continue as padding; it is
    # one run, never interleaved with the transcript's ordinary attributes.
    highlight = flags[2:]
    return len(flags) >= end and all(highlight[:end - 2]) and highlight == sorted(highlight, reverse=True)
