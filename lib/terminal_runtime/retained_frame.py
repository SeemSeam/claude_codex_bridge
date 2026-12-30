"""Repaint a bounded tmux screen capture without interpreting terminal input."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import stat
import sys
import unicodedata

MAX_FRAME_BYTES = 512 * 1024
_MAX_RECORD_BYTES = 4 * MAX_FRAME_BYTES
_SGR = re.compile(r'(\x1b\[[0-9;:]*m)')


def frame_rows(frame: dict) -> list[str]:
    cols, rows, screen = frame['cols'], frame['rows'], frame['screen']
    if (type(cols) is not int or type(rows) is not int or not 1 <= cols <= 1000 or not 1 <= rows <= 1000
            or not isinstance(screen, str) or len(screen.encode('utf-8')) > MAX_FRAME_BYTES):
        raise ValueError('invalid retained frame')
    lines = screen.split('\n')
    if len(lines) != rows + 1 or lines[-1] != '':
        raise ValueError('incomplete retained frame')
    for line in lines[:-1]:
        if any(unicodedata.category(char) == 'Cc' for char in _SGR.sub('', line)):
            raise ValueError('unexpected terminal control in retained frame')
    return lines[:-1]


def capture(run_tmux, pane: str, *, retain_screen=True) -> dict:
    geometry = ('display-message', '-p', '-t', pane, '#{pane_width} #{pane_height}')
    size = run_tmux(*geometry)
    cols, rows = map(int, size.split())
    # Trailing cells can carry a background color.
    screen = (run_tmux('capture-pane', '-p', '-e', '-N', '-t', pane, strip=False)
              if retain_screen else '\n' * rows)
    if run_tmux(*geometry) != size:
        raise ValueError('pane_resized')
    mode = run_tmux('show-options', '-p', '-q', '-t', pane, 'remain-on-exit-format', strip=False)
    if mode:
        mode = run_tmux('show-options', '-p', '-v', '-t', pane, 'remain-on-exit-format', strip=False)
    frame = dict(cols=cols, rows=rows, screen=screen, exit_format=mode.removesuffix('\n') if mode else None)
    frame_rows(frame)
    return frame


def repaint(frame: dict, *, size: tuple[int, int] | None = None) -> str:
    lines = frame_rows(frame)
    narrower = size is not None and size[0] < frame['cols']
    if size is not None:
        lines = lines[:size[1]]
    if narrower:
        lines = [_clip_row(line, size[0]) for line in lines]
    # Position rows explicitly, so painting the bottom row never scrolls the screen.
    start = '\x1b[0m\x1b[2J' + ('\x1b[?7l' if narrower else '')
    end = '\x1b[0m' + ('\x1b[?7h' if narrower else '')
    return start + ''.join(
        f'\x1b[{row};1H{line}' for row, line in enumerate(lines, 1) if line
    ) + end


def _clip_row(line: str, width: int) -> str:
    # Preserve SGR beyond the clip boundary because capture styles can span rows.
    parts = _SGR.split(line)
    remaining = width
    output = []
    for index, part in enumerate(parts):
        if index % 2:
            output.append(part)
            continue
        for char in part:
            if unicodedata.category(char) in {'Mn', 'Me', 'Cf'}:
                cells = 0
            else:
                cells = 2 if unicodedata.east_asian_width(char) in {'F', 'W'} else 1
            if cells > remaining:
                remaining = -1
                break
            remaining -= cells
            output.append(char)
    return ''.join(output)


def read_record(path: Path) -> dict:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ValueError('unsafe retained frame record')
        raw = stream.read(_MAX_RECORD_BYTES + 1)
    if len(raw) > _MAX_RECORD_BYTES:
        raise ValueError('retained frame record too large')
    record = json.loads(raw)
    if not isinstance(record, dict):
        raise ValueError('invalid retained frame record')
    return record


def _paint_saved_frame(path: Path) -> None:
    size = os.get_terminal_size(sys.stdout.fileno())
    sys.stdout.buffer.write(repaint(read_record(path)['frame'], size=size).encode('utf-8'))
    sys.stdout.buffer.flush()


if __name__ == '__main__':
    try:
        _paint_saved_frame(Path(sys.argv[1]))
    except (IndexError, KeyError, OSError, TypeError, ValueError):
        # The pane is a native display. The daemon checks the painter's exit status.
        sys.exit(1)
