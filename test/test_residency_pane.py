"""Terminal edge cases of the residency worker status pane: addressing, clipping, resize, churn, failure."""
from __future__ import annotations

import os
import re
import unicodedata

import pytest

from provider_backends.residency import pane

SGR = re.compile(r"\x1b\[[0-9;]*m")
ROW = re.compile(r"\x1b\[(\d+);1H\x1b\[2K([^\x1b]*)")
STAMPED = re.compile(r"\d\d:\d\d:\d\d ([^\s\x1b]+)")


class Tty:
    """A stdout-like terminal that keeps what was written to it."""

    encoding = "utf-8"

    def __init__(self, tty: bool = True) -> None:
        self.tty, self.written, self.fail = tty, [], False

    def isatty(self) -> bool:
        return self.tty

    def fileno(self) -> int:
        return 7  # any descriptor: the size comes from the patched ioctl of the rig

    def write(self, text: str) -> None:
        if self.fail:
            raise OSError("display gone")
        self.written.append(text)

    def flush(self) -> None:
        pass


def _cells(text: str) -> int:
    return sum(0 if unicodedata.category(char) in ("Mn", "Me") else
               2 if unicodedata.east_asian_width(char) in ("W", "F") else 1 for char in text)


def _rows(frame: str) -> list[str]:
    """The addressed rows of a frame without colour, top row first."""
    plain = SGR.sub("", frame)
    return [text for _, text in sorted(ROW.findall(plain), key=lambda match: int(match[0]))]


class Rig:
    """A 30x8 terminal whose clock only moves when a test moves it."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.size, self.clock, self.tty = [30, 8], [1000.0], Tty()
        monkeypatch.setenv("TERM", "screen-256color")
        monkeypatch.delenv("NO_COLOR", raising=False)
        monkeypatch.setattr(os, "get_terminal_size", lambda fd: os.terminal_size(self.size))
        monkeypatch.setattr(pane, "MONOTONIC", lambda: self.clock[0])

    def resize(self, cols: int, lines: int) -> None:
        self.size[:] = (cols, lines)

    def advance(self, seconds: float) -> None:
        self.clock[0] += seconds

    def take(self) -> str:
        """Everything written since the last look, without colour."""
        text = SGR.sub("", "".join(self.tty.written))
        self.tty.written.clear()
        return text


@pytest.fixture
def rig(monkeypatch: pytest.MonkeyPatch) -> Rig:
    return Rig(monkeypatch)


def test_nothing_is_drawn_without_a_capable_terminal(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TERM", "xterm-256color")
    plain = Tty(tty=False)
    worker = pane.WorkerPane("alpha", "codex", "auto", stream=plain)
    worker.update("resident")
    assert worker.enabled is False and plain.written == []
    for term in "dumb", "":
        monkeypatch.setenv("TERM", term)
        stream = Tty()
        worker = pane.WorkerPane("alpha", "codex", "auto", stream=stream)
        worker.update("resident")
        assert worker.enabled is False and stream.written == []


def test_frame_addresses_its_rows_in_place_and_parks_the_cursor_below(rig: Rig) -> None:
    worker = pane.WorkerPane("alpha", "codex", "auto", stream=rig.tty)
    worker.update("resident", busy=False, saved=True)
    frame = rig.take()
    assert _rows(frame) == ["alpha · codex · auto", "[*] 驻留中  不足1分", "无进行中任务",
                            "检查点已保存 · 原生进程已启动", "仅邮箱通信 · 不接收键盘输入"]
    assert frame.endswith("\x1b[6;1H")  # five rows in eight lines: the cursor keeps a row of its own
    assert "\n" not in frame and "\x1b[?25" not in frame  # nothing scrolls, the cursor stays visible


def test_an_idle_pane_ticks_by_the_minute_and_writes_only_the_elapsed_row(rig: Rig) -> None:
    worker = pane.WorkerPane("alpha", "codex", "auto", stream=rig.tty)
    worker.update("resident", busy=False)
    assert _rows(rig.take())[1] == "[*] 驻留中  不足1分"
    rig.advance(59)
    worker.update("resident", busy=False)
    assert rig.take() == ""
    rig.advance(1)
    worker.update("resident", busy=False)
    assert rig.take() == "\x1b[2;1H\x1b[2K[*] 驻留中  1分\x1b[6;1H"  # the changed row alone, then the cursor
    rig.advance(3660)
    worker.update("resident", busy=False)
    assert _rows(rig.take()) == ["[*] 驻留中  1小时02分"]  # the changed row alone
    rig.advance(1.1)
    worker.update("resident", busy=True)  # a task is drawn at once and ticks by the second, in its own row
    assert _rows(rig.take()) == ["任务执行中 · 0秒"]  # the phase's row keeps its own duration
    rig.advance(2.1)
    worker.update("resident", busy=True)
    assert rig.take() == "\x1b[3;1H\x1b[2K任务执行中 · 2秒\x1b[6;1H"


def test_wide_text_is_clipped_to_whole_cells(rig: Rig) -> None:
    rig.resize(11, 3)
    worker = pane.WorkerPane("alpha", "codex", "auto", stream=rig.tty)
    worker.update("hibernated", saved=True)
    frame = rig.take()
    rows = _rows(frame)
    assert rows == ["alpha", "[z] 已休眠"]  # the full heading and the elapsed did not fit, nor did half a character
    assert all(_cells(text) <= 11 for text in rows)
    assert frame.endswith("\x1b[3;1H")  # two rows in three lines: the cursor keeps a row of its own


def test_resize_starts_the_frame_over_and_a_shorter_frame_clears_its_rows(rig: Rig) -> None:
    worker = pane.WorkerPane("alpha", "codex", "auto", stream=rig.tty)
    worker.update("resident", outcome="failed")
    assert len(_rows(rig.take())) == 5
    rig.advance(0.5)
    worker.update("resident")  # the activity row goes: its row is erased, nothing else moves
    assert "\x1b[5;1H\x1b[2K\x1b[5;1H" in rig.take()
    rig.resize(20, 4)
    rig.advance(0.5)
    worker.update("resident")  # noticed on this turn, without waiting for a tick
    frame = rig.take()
    assert frame.startswith("\x1b[H\x1b[J")
    assert [int(number) for number, _ in ROW.findall(frame)] == [1, 2, 3] and frame.endswith("\x1b[4;1H")


def test_identity_is_sanitised_and_unknown_values_stay_unknown(rig: Rig) -> None:
    worker = pane.WorkerPane("\x1b[31malpha\u202e", "cod\x1b[2Jx", "auto\u200b", stream=rig.tty)
    worker.update("resident", outcome="exploded", busy="yes")
    frame = rig.take()
    assert _rows(frame)[0] == "alpha · codx · auto"
    assert not any(mark in frame for mark in ("\x1b[31m", "\x1b[2J", "\u202e", "\u200b", "exploded", "yes"))
    rig.advance(0.5)
    worker.update("limbo")
    assert _rows(rig.take())[0] == "[?] 状态未知  不足1分"  # only the changed rows are addressed, the status row first


def test_history_keeps_the_recent_phase_changes_with_their_times(rig: Rig) -> None:
    worker = pane.WorkerPane("alpha", "codex", "auto", stream=rig.tty)
    for phase in "cold", "waking":
        worker.update(phase)
        rig.advance(1.5)
        rig.take()  # each frame is inspected alone
    worker.update("resident")
    assert STAMPED.findall(rig.take()) == ["唤醒中", "待唤醒"]  # earlier states, latest first
    rig.resize(30, 6)
    rig.advance(0.5)  # past the draw interval: a resize is drawn on a later turn
    worker.update("resident")
    assert STAMPED.findall(rig.take()) == ["唤醒中"]  # only the latest earlier change fits


def test_no_color_keeps_the_frame_plain(rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NO_COLOR", "")
    worker = pane.WorkerPane("alpha", "codex", "auto", stream=rig.tty)
    worker.update("resident")
    raw = "".join(rig.tty.written)
    assert "[*] 驻留中  不足1分" in _rows(raw) and not SGR.search(raw)


def test_a_broken_display_is_dropped_and_never_reaches_the_worker(rig: Rig) -> None:
    worker = pane.WorkerPane("alpha", "codex", "auto", stream=rig.tty)
    rig.tty.fail = True
    worker.update("resident")
    assert worker.enabled is False
    rig.tty.fail = False
    rig.advance(5)
    worker.update("waking")
    assert rig.take() == ""


def test_a_terminal_without_room_writes_no_line(rig: Rig) -> None:
    worker = pane.WorkerPane("alpha", "codex", "auto", stream=rig.tty)
    worker.update("resident")
    rig.take()
    rig.resize(1, 1)
    rig.advance(0.5)
    worker.update("resident")
    assert rig.take() == "\x1b[H\x1b[J\x1b[1;1H"


def test_a_native_worker_names_its_keyboard_and_redraws_whole_once_its_screen_is_gone(rig: Rig) -> None:
    rig.resize(80, 8)  # the whole footer fits
    worker = pane.WorkerPane("alpha", "pi", "auto", stream=rig.tty, native=True)
    worker.update("hibernated", saved=True)
    rows = _rows(rig.take())
    footer = rows[-1]
    assert "打字唤醒" in footer and "Alt+Shift+W 仅唤醒" in footer and "按 Enter 发送" in footer
    assert pane.FOOTER not in rows
    rig.advance(0.5)
    worker.reset()  # Pi's own screen drew over the frame and released the terminal
    worker.update("hibernated", saved=True)  # the same state: nothing changed, yet everything is drawn again
    frame = rig.take()
    assert frame.startswith("\x1b[H\x1b[J")  # the native screen's rows go first
    assert _rows(frame) == rows
    rig.advance(0.5)
    worker.update("hibernated", saved=True)
    assert rig.take() == ""  # an unchanged frame after the redraw stays quiet
