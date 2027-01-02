"""Read only the current default tmux composer; unknown layouts fail closed."""
from __future__ import annotations

import re
from dataclasses import dataclass

_SGR = re.compile(r'\x1b\[([0-9;]*)m')
_ANSI = re.compile(r'\x1b\[[0-?]*[ -/]*[@-~]')
_BORDER = re.compile(r'^─{8,}(?:\s\S.*\s─+)?\s*$')
_CODEX_BORDER = re.compile(r'─{8,}')
_CODEX_SHORTCUT_HINT = re.compile(r'^  (?:← for agents · )?\? for shortcuts\b')
_CODEX_COMPACT_HINT = re.compile(
    r'← for agents|(?:← for agents +)?⚠ [1-9]\d*(?: warnings? · f2 to view| · f2)?'
    r'|(?:100|[1-9]?\d)% context left'
)
_CODEX_GOAL_HINT = re.compile(
    r'(?:← for agents +)?Goal (?:stalled|paused) \(/goal resume\)(?: · ⚠ [1-9]\d* · f2)?'
)


@dataclass(frozen=True)
class Observation:
    state: str
    binding: str
    reason: str


def _styled_lines(text: str) -> list[list[tuple[str, bool, bool]]]:
    lines = [[]]
    dim = inverse = False
    pos = 0
    while pos < len(text):
        match = _SGR.match(text, pos)
        if match:
            codes = [int(value or 0) for value in match.group(1).split(';')]
            index = 0
            while index < len(codes):
                code = codes[index]
                if code == 0:
                    dim = inverse = False
                elif code == 2:
                    dim = True
                elif code == 22:
                    dim = False
                elif code == 7:
                    inverse = True
                elif code == 27:
                    inverse = False
                elif code in {38, 48, 58} and index+1 < len(codes):
                    index += 4 if codes[index+1] == 2 else 2
                index += 1
            pos = match.end()
            continue
        other = _ANSI.match(text, pos)
        if other:
            pos = other.end()
            continue
        char = text[pos]
        if char == '\n':
            lines.append([])
        else:
            lines[-1].append((char, dim, inverse))
        pos += 1
    return lines


def inspect_screen(provider: str, screen: dict, *, binding: str) -> Observation:
    styled = _styled_lines(screen['text'])
    lines = [''.join(char for char, _, _ in line) for line in styled]
    cursor_x, cursor_y = screen['cursor_x'], screen['cursor_y']
    def result(state, reason):
        return Observation(state, binding, reason)
    if provider == 'codex':
        arrows = [i for i, line in enumerate(lines) if line.startswith('›') and i <= cursor_y]
        if not arrows:
            return result('unknown', 'composer_missing')
        top = arrows[-1]
        if _codex_busy(lines[:top]):
            return result('unknown', 'provider_busy')
        # Default main composer has a status footer below the cursor. Selection
        # menus use the same arrow; their confirmation footer is not accepted.
        border_width = _codex_border_width(lines, cursor_y)
        bordered_empty = border_width > 0 and _codex_native_placeholder(lines, cursor_x, cursor_y)
        footer = _codex_footer(lines, styled, cursor_x, cursor_y, bordered_empty=bordered_empty)
        if footer is None:
            if border_width and not bordered_empty and lines[cursor_y].startswith('› ') and lines[cursor_y][2:].strip():
                # Codex hides its shortcut hint while typing in a narrow
                # bordered composer. Visible text still blocks dispatch.
                return result('nonempty', 'codex_draft')
            if border_width and _codex_compact_empty(lines, styled, cursor_x, cursor_y, border_width):
                return result('empty', 'codex_placeholder')
            return result('unknown', 'composer_layout_unknown')
        if _editor_mode_in_footer(lines[footer:]):
            return result('unknown', 'unsupported_editor_mode')
        if bordered_empty:
            return result('empty', 'codex_placeholder')
        content = lines[top][2:]
        # Styled terminal rows may retain right-hand padding. This is still
        # the fixed placeholder at its initial cursor, not a typed draft.
        if (content.rstrip(' ') in _CODEX_PLACEHOLDERS
                and cursor_y == top and cursor_x == 2):
            if all(not line.strip() for line in lines[top+1:footer]):
                return result('empty', 'codex_placeholder')
        if any(line.strip() for line in [content, *lines[top+1:footer]]) or cursor_y != top or cursor_x > 2:
            return result('nonempty', 'codex_draft')
        return result('unknown', 'codex_no_placeholder')
    if provider != 'claude':
        return result('unknown', 'unsupported_provider')
    borders = [i for i, line in enumerate(lines) if _BORDER.fullmatch(line)]
    pairs = [(a, b) for a, b in zip(borders, borders[1:]) if a < cursor_y < b]
    if not pairs:
        return result('unknown', 'composer_layout_unknown')
    top, bottom = pairs[-1]
    if not lines[top+1].startswith('❯'):
        return result('unknown', 'composer_not_focused')
    # Claude may show elapsed time/tokens without an "esc to interrupt" hint.
    # Its animated flower + ellipsis is distinct from completed "Worked for"
    # status and normal assistant bullets. Never inspect the draft for status.
    if any(re.match(r'^[✢✳✶✻✽·]\s+.*(?:…|\.\.\.)', line) for line in lines[:top]):
        return result('unknown', 'provider_busy')
    if _editor_mode_in_footer(lines[bottom+1:]):
        return result('unknown', 'unsupported_editor_mode')
    content = styled[top+1][2:] + [cell for row in styled[top+2:bottom] for cell in row]
    visible = [cell for cell in content if not cell[0].isspace()]
    if not visible:
        if bottom == top+2 and cursor_y == top+1 and cursor_x == 2:
            return result('empty', 'claude_blank')
        return result('nonempty', 'claude_whitespace_draft')
    # A virtual cursor may render the first ghost character in inverse video.
    # Require the rest to be dim, and at least one actual dim glyph.
    ghost = all(dim or (index == 0 and inverse) for index, (_, dim, inverse) in enumerate(visible))
    if ghost and any(dim for _, dim, _ in visible) and cursor_x == 2 and cursor_y == top+1:
        if 'Press up to edit queued messages' in lines[top+1]:
            return result('unknown', 'provider_native_queue_pending')
        return result('empty', 'claude_ghost')
    return result('nonempty', 'claude_draft')


def _codex_busy(lines: list[str]) -> bool:
    from provider_pane_status.codex_pane import (
        CODEX_RECONNECT_LINE_RE, CODEX_TOOL_LINE_RE, CODEX_WORKING_LINE_RE,
        WORKED_FOR_RE,
    )

    active = completed = -1
    for index, line in enumerate(lines):
        # A wrapped native row may continue on indented lines, never on the
        # next assistant bullet or a user prompt. Reuse the status vocabulary
        # rather than treating arbitrary quoted interrupt hints as activity.
        parts = [line]
        for continuation in lines[index+1:index+3]:
            if not continuation.strip() or not continuation.startswith('  '):
                break
            parts.append(continuation.strip())
        status = ' '.join(parts)
        # Fullscreen Codex 0.159.2 renders this native summary with two-space
        # indentation instead of a bullet. Keep the same timer grammar.
        completed_status = re.sub(r'^  (?=worked\s+for\b)', '• ', status, flags=re.I)
        if WORKED_FOR_RE.match(completed_status):
            completed = index
        if any(pattern.match(status) for pattern in (
                CODEX_RECONNECT_LINE_RE, CODEX_TOOL_LINE_RE, CODEX_WORKING_LINE_RE)):
            active = index
    return active > completed


def _codex_border_width(lines: list[str], cursor_y: int) -> int:
    # The bordered composer has a full-width rule on either side of the input.
    if not 0 < cursor_y < len(lines) - 2:
        return 0
    lower = lines[cursor_y + 1].rstrip(' ')
    if _CODEX_BORDER.fullmatch(lower) and lines[cursor_y - 1].rstrip(' ') == lower:
        return len(lower)
    return 0


def _codex_compact_empty(lines, styled, cursor_x: int, cursor_y: int, border_width: int) -> bool:
    row = lines[cursor_y].rstrip(' ')
    if cursor_x != 2 or not row.startswith('› '):
        return False
    # The prompt occupies two columns and the bordered render leaves one column
    # on the right. Require the exact visible slice and the native dim style.
    visible_width = border_width - 3
    if not any(row[2:] == text[:visible_width].rstrip(' ') for text in _CODEX_PLACEHOLDERS):
        return False
    if any(not dim for char, dim, _ in styled[cursor_y][2:] if char != ' '):
        return False

    # Codex drops the shortcuts hint when space is limited, including when a
    # warning takes space in the footer. Match the entire compact hint row.
    footer = lines[cursor_y + 2:]
    while footer and not footer[-1].strip():
        footer.pop()
    if not footer or _editor_mode_in_footer(footer):
        return False
    hint = footer[-1]
    # A paused goal replaces the shortcuts, and a custom status can wrap
    # below the border. Never infer emptiness from status text alone.
    if hint.startswith('  ') and (_CODEX_GOAL_HINT.fullmatch(hint.strip(' '))
                                   or len(footer) == 3 and _CODEX_COMPACT_HINT.fullmatch(hint.strip(' '))):
        return (len(footer) in {2, 3} and footer[0].startswith('  ') and ' · ' in footer[0]
                and all(row.startswith('  ') and row.strip() for row in footer[1:-1]))
    if len(footer) > 2:
        return False
    if not hint.startswith('  ') or not _CODEX_COMPACT_HINT.fullmatch(hint.strip(' ')):
        return False
    if len(footer) == 1:
        return True
    status = footer[0].rstrip(' ')
    return status.startswith('  ') and (' · ' in status or status.endswith('…'))


def _codex_footer(lines, styled, cursor_x: int, cursor_y: int, *, bordered_empty: bool) -> int | None:
    # The native status/hint region follows a blank separator or a verified
    # composer border. Keep model labels opaque and validate continuation rows.
    footer = next((i for i in range(len(lines)-1, cursor_y, -1) if lines[i].strip()), None)
    if footer is None:
        return None
    bottom = footer
    separator = cursor_y + 1 if bordered_empty else cursor_y
    while footer > separator + 1 and lines[footer-1].strip():
        footer -= 1
    if bordered_empty:
        if footer != separator + 1:
            return None
    elif footer <= cursor_y+1 or lines[footer-1].strip():
        return None
    first_hint = footer + 1
    if bordered_empty and bottom > footer + 1 and ' · ' in lines[footer]:
        for index in range(footer + 1, bottom + 1):
            if _CODEX_SHORTCUT_HINT.match(lines[index]):
                first_hint = index
                break
            if not lines[index].startswith('  '):
                break
    if any(not _CODEX_SHORTCUT_HINT.match(row) for row in lines[first_hint:bottom+1]):
        return None
    row = lines[footer]
    if not row.startswith('  '):
        return None
    if re.match(r'^  (?:\d+% [Cc]ontext\b|\? for shortcuts\b)', row):
        return footer
    if re.fullmatch(r'  Context (?:100|[1-9]?\d)% left *', row):
        return footer
    # Custom status bars separate fields with a middle dot. Require the
    # rendering attribute as well as spacing; ordinary draft prose is not a
    # status bar just because it contains a dot or a model-like word.
    if any(char == '·' and dim and 0 < i < len(row)-1
           and row[i-1:i+2] == ' · '
           for i, (char, dim, _) in enumerate(styled[footer])):
        return footer
    # Newer builds may stop dimming the composer placeholder and status fields
    # alike. Authorize only the EMPTY native composer in that layout: a known
    # placeholder text at the initial cursor, no continuation text. Plain
    # draft prose and arbitrary model labels cannot establish a boundary for
    # clearing nonempty input. Unknown draft layouts still fail closed.
    if bordered_empty or (_codex_native_placeholder(lines, cursor_x, cursor_y)
            and all(not line.strip() for line in lines[cursor_y+1:footer])):
        return footer
    return None


_CODEX_PLACEHOLDERS = ('Ask Codex to do anything', 'Implement {feature}')


def _codex_native_placeholder(lines, cursor_x: int, cursor_y: int) -> bool:
    # The native empty-composer placeholder. Newer builds may drop the dim
    # attribute and change the wording, so accept the known placeholder texts
    # regardless of attribute; anything else still fails closed.
    if cursor_x != 2 or cursor_y >= len(lines):
        return False
    content = lines[cursor_y].rstrip(' ')
    return content.startswith('› ') and content[2:] in _CODEX_PLACEHOLDERS


def _editor_mode_in_footer(lines: list[str]) -> bool:
    return any(re.search(r'\b(?:INSERT|NORMAL|VISUAL)\b', line) for line in lines)
