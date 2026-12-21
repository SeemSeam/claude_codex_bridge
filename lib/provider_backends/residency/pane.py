"""Status pane of one residency worker, drawn on its terminal from what the serve loop already holds.

``WorkerPane`` is created next to the existing non-TTY banner and fed from the serve loop with
``update``.  It decides alone whether anything is drawn (a terminal on stdout, a capable ``TERM``)
and writes nothing else: no probe, timer or thread.  A frame is written in place with every row
addressed absolutely, so it never scrolls the pane, never hides the cursor and leaves whatever the
worker printed below the frame alone.  Only rows whose text changed are written, and only for a new
state, a resize or an elapsed tick (a running task's row each second, the phase's row each minute), so an idle
pane stays quiet in the pane log.

A worker whose native terminal takes the keyboard (``native``) says so in its footer instead of the
mailbox-only note, and nothing is drawn while that terminal owns the screen; ``reset`` then draws the
frame whole again once the native screen is gone.
"""
from __future__ import annotations

import os
import re
import sys
import time
import unicodedata

MONOTONIC = time.monotonic
MIN_INTERVAL_S = 0.2  # a state that flaps is drawn at most this often; its last change is never lost
HISTORY_LIMIT = 8
RESET = "\x1b[0m"
FOOTER = "仅邮箱通信 · 不接收键盘输入"
NATIVE_FOOTER = "打字唤醒 · Alt+Shift+W 仅唤醒 · 进入 Pi 后按 Enter 发送"
_CHECKPOINT = {True: "检查点已保存", False: "无检查点"}
_BUSY = {True: "任务执行中", False: "无进行中任务"}
_OUTCOME = {"completed": "上次任务完成", "failed": "上次任务失败", "cancelled": "上次任务已取消"}
# Only a proven checkpoint says what a wake makes of the session: without one the bound launch may still
# restore a session, so nothing is promised but the start itself.
_RESTORE = {True: "唤醒时恢复会话", False: "有任务时自动启动", None: "等待唤醒"}
# phase: symbol, label, SGR colour, hint (by proven checkpoint, or one text)
PHASES = {
    "cold": ("[-]", "待唤醒", "90", _RESTORE),
    "waking": ("[>]", "唤醒中", "33", {True: "正在恢复会话", False: "正在启动", None: "正在唤醒"}),
    "resident": ("[*]", "驻留中", "32", "原生进程已启动"),  # never a promise to take a task: one may run, or the activity be unknown
    "quiescing": ("[<]", "休眠中", "36", "正在关闭会话"),
    "hibernated": ("[z]", "已休眠", "34", _RESTORE),
    "blocked": ("[!]", "已阻塞", "31", "无法确认会话，仅响应状态查询"),
}
_UNKNOWN = ("[?]", "状态未知", "90", "等待状态上报")  # a phase outside the contract is shown, never guessed
_CSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")  # introducer, parameter and intermediate bytes, final byte

def _cells(char: str) -> int:
    """Columns a character takes in the terminal: CJK characters take two, combining marks none."""
    if unicodedata.category(char) in ("Mn", "Me"):
        return 0
    return 2 if unicodedata.east_asian_width(char) in ("W", "F") else 1


def _width(text: str) -> int:
    return sum(_cells(char) for char in text)


def _clip(text: str, width: int) -> str:
    """``text`` cut to ``width`` cells, never splitting a wide character."""
    out, used = [], 0
    for char in text:
        used += _cells(char)
        if used > width:
            break
        out.append(char)
    return "".join(out)


def _line(width: int, parts) -> tuple[str, str]:
    """``(plain, styled)``: the row's ``(text, SGR)`` parts clipped to ``width`` cells in order."""
    plain, styled, room = [], [], width
    for text, sgr in parts:
        piece = _clip(text, room)
        if len(piece) < len(text):
            piece = piece.rstrip(" ")  # the cut fell inside separating spaces, which carry nothing
        room -= _width(piece)
        plain.append(piece)
        styled.append(sgr + piece + RESET if sgr and piece else piece)
    return "".join(plain), "".join(styled)


def _clean(text, limit: int) -> str:
    """Printable text only: a CSI escape sequence goes whole (its letters are not text), then
    ``str.isprintable`` drops C0/C1 controls, format characters such as zero-width marks and bidi
    overrides, surrogates and private use."""
    return "".join(char for char in _CSI.sub("", str(text)) if char.isprintable())[:limit]


def _elapsed(seconds: float, busy: bool) -> str:
    """Seconds only while a task runs: a state at rest is read to the minute, then to the hour."""
    if seconds < 60:
        return f"{int(seconds)}秒" if busy else "不足1分"
    if seconds < 3600:
        return f"{int(seconds // 60)}分{int(seconds % 60):02d}秒" if busy else f"{int(seconds // 60)}分"
    if seconds < 86400:
        return f"{int(seconds // 3600)}小时{int(seconds % 3600 // 60):02d}分"
    return f"{int(seconds // 86400)}天{int(seconds % 86400 // 3600):02d}小时"


def _due(since: float, now: float, busy: bool) -> float:
    """When the elapsed display of a state first observed at ``since`` next changes."""
    elapsed = max(0.0, now - since)
    step = 1.0 if busy and elapsed < 3600 else 60.0 if elapsed < 86400 else 3600.0
    return since + (int(elapsed // step) + 1) * step


class WorkerPane:
    """One worker's status on its terminal; ``enabled`` tells whether anything will be drawn."""

    def __init__(self, actor: str, provider: str, mode: str, *, stream=None, native: bool = False) -> None:
        self._stream = sys.stdout if stream is None else stream
        self._color = "NO_COLOR" not in os.environ
        self._fileno = None
        self._enabled = self._terminal()
        self._actor, self._provider, self._mode = (_clean(value, 32) for value in (actor, provider, mode))
        self._state = None  # (phase, busy, saved, outcome) last observed
        self._since = 0.0  # monotonic time the current phase was first observed
        self._busy_since = 0.0  # monotonic time the running task was first observed
        self._due = 0.0  # when the elapsed display next changes
        self._not_before = 0.0
        self._dirty = False
        self._history = []  # (clock time, phase label) of the observed phase changes, oldest first
        self._plain = ()  # the rows on screen
        self._geometry = None  # (columns, lines) they were drawn at
        self._stale = False  # something else wrote over the terminal: clear it and draw every row
        self._footer = NATIVE_FOOTER if native else FOOTER

    @property
    def enabled(self) -> bool:
        return self._enabled

    def reset(self) -> None:
        """The screen is no longer the frame's: the next ``update`` clears the terminal and draws whole."""
        self._plain, self._geometry, self._stale = (), None, True
        self._dirty = True

    def update(self, phase: str, *, busy: bool | None = None, saved: bool | None = None,
               outcome: str | None = None) -> None:
        """Show what the serve loop holds now; cheap to call on every turn of the loop."""
        if not self._enabled:
            return
        try:
            now = MONOTONIC()
            self._dirty = self._observe(phase, busy, saved, outcome, now) or self._dirty
            if now < self._not_before:
                return
            size = os.get_terminal_size(self._fileno)
            geometry = (size.columns, size.lines)
            if not self._dirty and now < self._due and geometry == self._geometry:
                return
            due = _due(self._since, now, False)
            if self._state[1] is True:
                due = min(due, _due(self._busy_since, now, True))
            self._dirty, self._due, self._not_before = False, due, now + MIN_INTERVAL_S
            self._render(now, geometry)
        except (OSError, ValueError):  # the terminal is gone or cannot carry the text
            self._enabled = False  # the worker's job is not the display's

    def _terminal(self) -> bool:
        """stdout is a terminal that can carry the text; its descriptor is the one sized later."""
        stream = self._stream
        try:
            if stream is None or not stream.isatty() or os.environ.get("TERM", "") in ("", "dumb"):
                return False
            self._fileno = stream.fileno()
            "驻留中·".encode(stream.encoding or "ascii")
        except (LookupError, OSError, ValueError):
            return False
        return True

    def _observe(self, phase, busy, saved, outcome, now: float) -> bool:
        """Record what the loop holds, unknown values as unknown; True when anything drawn changed."""
        state = (phase, busy if isinstance(busy, bool) else None, saved if isinstance(saved, bool) else None,
                 outcome if outcome in _OUTCOME else None)
        if state == self._state:
            return False
        if self._state is None or phase != self._state[0]:
            self._since = now
            self._history.append((time.strftime("%H:%M:%S", time.localtime()), PHASES.get(phase, _UNKNOWN)[1]))
            del self._history[:-HISTORY_LIMIT]
        if state[1] is True and (self._state is None or self._state[1] is not True):
            self._busy_since = now
        self._state = state
        return True

    def _sgr(self, code: str) -> str:
        return f"\x1b[{code}m" if self._color else ""

    def _rows(self, cols: int, now: float) -> list:
        """The frame's ``(text, SGR)`` parts, most important first: a narrow or short pane keeps the top."""
        phase, busy, saved, outcome = self._state
        symbol, label, colour, hints = PHASES.get(phase, _UNKNOWN)
        colour = self._sgr("1;" + colour)
        heading = next((text for text in (f"{self._actor} · {self._provider} · {self._mode}",
                                          f"{self._actor} · {self._provider}", self._actor)
                        if _clip(text, cols) == text), _clip(self._actor, cols))
        rows = [[(heading, self._sgr("1;36"))],
                [(symbol + " ", colour), (label, colour), ("  " + _elapsed(now - self._since, False), "")]]
        task = f"{_BUSY[True]} · {_elapsed(now - self._busy_since, True)}" if busy is True else _BUSY.get(busy)
        activity = " · ".join(text for text in (task, _OUTCOME.get(outcome)) if text)
        if activity:
            rows.append([(activity, "")])
        hint = hints[saved] if isinstance(hints, dict) else hints
        rows.append([(" · ".join(text for text in (_CHECKPOINT.get(saved), hint) if text), "")])
        rows.append([(self._footer, self._sgr("90"))])
        rows.extend([(f"{stamp} {name}", self._sgr("90"))] for stamp, name in reversed(self._history[:-1]))
        return rows

    def _render(self, now: float, geometry: tuple[int, int]) -> None:
        cols, lines = geometry
        if cols < 1 or lines < 1:
            return
        rows = [_line(cols, parts) for parts in self._rows(cols, now)[:lines - 1]]
        plain = tuple(text for text, _ in rows)
        if plain == self._plain and geometry == self._geometry:
            return
        whole = self._stale or (self._geometry is not None and geometry != self._geometry)
        out = ["\x1b[H\x1b[J"] if whole else []  # a resize or a native screen may have moved the old rows anywhere
        moved = range(len(rows)) if whole else [
            number for number, (text, _) in enumerate(rows)
            if number >= len(self._plain) or text != self._plain[number]]  # only the rows whose text changed
        out.extend(f"\x1b[{number + 1};1H\x1b[2K{rows[number][1]}" for number in moved)
        if not whole:  # a frame that lost rows leaves nothing behind
            out.extend(f"\x1b[{number};1H\x1b[2K" for number in range(len(rows) + 1, len(self._plain) + 1))
        out.append(f"\x1b[{len(rows) + 1};1H")  # the visible cursor rests on the empty row below
        self._stream.write("".join(out))
        self._stream.flush()
        self._plain, self._geometry, self._stale = plain, geometry, False


__all__ = ["WorkerPane"]
