"""Native Pi terminal beside the mailbox worker: one ``pi`` child on its own PTY.

``NativeDriver`` is the verified driver of :mod:`provider_backends.residency.pi`
with its transport moved from RPC pipes to a real terminal. The CLI runs in its
native interactive mode, never ``--mode rpc``: a session leader whose PTY slave
is its controlling terminal, sized like the pane, so resizes reach the TUI as
``SIGWINCH`` and a closed master hangs it up like any terminal. The same single
child serves the mailbox over a private socketpair that only the bundled
``pi_native.ts`` extension holds: it is inherited as ``CCB_PI_CONTROL_FD`` and
survives the installed ``pi`` wrapper, because an inheritable descriptor passes
``exec``; it sits on descriptor 3, which Node marks close-on-exec at its startup,
so none of Pi's tool processes inherits it. Requests, responses and agent events
keep the RPC schema, so session identity, restore guards, checkpoints and task
proofs are those of the base driver; nothing is read from or written to the pane
here. The terminal relay owns the PTY master from ``attach`` until ``detach``.

The editor belongs to the user at the pane. The extension refuses a prompt sent
over a draft, a dialog is never cancelled by the worker, and a draft or a turn
in progress is reported (``editor_busy``, ``idle``) so nothing sleeps over it.
``close`` asks the extension to shut Pi down: a refusal leaves the child and
its terminal exactly as they were; only a confirmed exit tears them down.
"""
from __future__ import annotations

import fcntl
import os
import pty
import select
import shutil
import socket
import struct
import subprocess
import sys
import termios
from pathlib import Path

from . import pi

CONTROL_FD = "CCB_PI_CONTROL_FD"
CONTROL_SLOT = 3  # Node's startup marks descriptors 0-15 close-on-exec: no tool of Pi's inherits it.
_POLL_S = 0.5
# Runs first as the new session leader: it hands the PTY slave on stdio to the CLI as its
# controlling terminal and moves the control descriptor to its slot, closing the original.
_CONTROLLING = """import fcntl, os, sys, termios
fcntl.ioctl(0, termios.TIOCSCTTY, 0)
if {control} != 3:
    os.dup2({control}, 3)
    os.close({control})
os.execvp(sys.argv[1], sys.argv[1:])
"""


class NativeDriver(pi.Driver):
    """One native ``pi`` child for an agent's private home and state."""

    _input = _output = "control"
    _ignored = "pi native child ignored the shutdown request"

    def __init__(self, options: dict, terminal) -> None:
        super().__init__(options)
        if not all(callable(getattr(terminal, name, None)) for name in ("attach", "detach")):
            raise ValueError("pi native driver needs a terminal with attach and detach")
        if not os.path.isabs(sys.executable or ""):
            raise ValueError("pi native driver needs the supervisor's interpreter")
        self._terminal = terminal
        self._extension = str(Path(__file__).resolve().parent / "pi_native.ts")
        if not os.path.isfile(self._extension):
            raise ValueError("pi_native_extension_missing")
        self._control: socket.socket | None = None
        self._master: int | None = None
        self._attached = False
        self._editor_busy = False
        self._activity = 0

    # -- lifecycle ---------------------------------------------------------

    def _argv(self, resume) -> list[str]:
        argv = [self._executable, *self._args, "--session-dir", self._sessions]
        if resume:
            argv += ["--session", resume[1]]
        return argv + ["--extension", self._extension]

    def _launch(self, argv, env) -> subprocess.Popen:
        parent, child = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
        held = [parent.fileno(), child.fileno()]
        try:
            master, slave = pty.openpty()
            held += [master, slave]
            columns, lines = shutil.get_terminal_size()
            fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", lines, columns, 0, 0))
            proc = subprocess.Popen(
                [sys.executable, "-I", "-c", _CONTROLLING.format(control=child.fileno()), *argv],
                stdin=slave, stdout=slave, stderr=slave, cwd=str(self._cwd), env=dict(env, **{CONTROL_FD: str(CONTROL_SLOT)}),
                start_new_session=True, pass_fds=(child.fileno(),))
        except BaseException:
            for descriptor in held:
                os.close(descriptor)
            raise
        child.close()  # Only the child's copy may outlive the launch, or the end never shows.
        os.close(slave)
        self._control, self._master = parent, master
        return proc

    def _started(self, proc) -> None:
        """The pane drains the child's output from the first byte on, before Pi is asked anything."""
        master, self._master = self._master, None
        try:
            self._terminal.attach(master)  # Takes the descriptor, its close included.
        except BaseException:
            os.close(master)  # Not taken: still this driver's to close.
            raise
        self._attached = True

    def _lines(self, proc):
        """The control socket, raw line by raw line, until Pi closes it or is gone."""
        descriptor = self._control.fileno()
        buffer = b""
        while True:
            if not select.select([descriptor], [], [], _POLL_S)[0]:
                if proc.returncode is not None or pi._exited(proc, 0):
                    return  # A leaked copy of the descriptor withholds the end; the child is gone anyway.
                continue
            try:
                chunk = os.read(descriptor, 65536)
            except OSError:
                break
            if not chunk:
                break
            buffer += chunk
            *lines, buffer = buffer.split(b"\n")
            for line in lines:
                yield line + b"\n"
        if buffer:
            yield buffer

    def _send_line(self, line: bytes) -> None:
        self._control.sendall(line)

    def _stop(self, proc) -> None:
        with self._lock:
            fault = self._fault
        if fault is not None or proc.poll() is not None:
            return  # Already gone or broken: nothing is asked of it.
        try:
            response = self._request(pi._CLOSE_BUDGET, type="shutdown")
        except pi.PiProtocolError:
            if proc.returncode is None and not pi._exited(proc, pi._CLOSE_BUDGET):
                raise
            return  # It exited on the request before its answer could be read.
        except TimeoutError:
            raise TimeoutError(self._ignored) from None
        if response.get("success") is not True:
            with self._lock:
                self._closing = False  # Refused: the child stays and keeps serving.
            raise RuntimeError("pi_native_shutdown_refused")

    def close(self) -> None:
        super().close()
        self._release()

    def destroy(self) -> None:
        try:
            super().destroy()
        finally:
            self._release()

    def _release(self) -> None:
        """No child is left: the terminal sleeps again and nothing of the child's stays open."""
        master, self._master = self._master, None
        control, self._control = self._control, None
        if master is not None:
            os.close(master)  # Never attached, so never the terminal's.
        if control is not None:
            control.close()
        if self._attached:
            self._attached = False
            self._terminal.detach()

    def final(self) -> dict | None:
        """The durable checkpoint of the bound session once its child is gone, proven from
        the on-disk history alone: ``None`` when no history was ever written, ``ValueError``
        when a file exists that is not a provable history of that session."""
        with self._lock:
            session_id, path = self._session_id, self._session_path
        if not path or not os.path.lexists(path):
            return None
        revision, leaf = pi._history(path, session_id)
        return {"session_path": path, "leaf_id": leaf, "revision": revision}

    # -- observation -------------------------------------------------------

    def _observe(self) -> tuple[dict, tuple[str, str] | None, str | None]:
        data, history, reason = super()._observe()
        editor, activity, busy = data.get("editorBusy"), data.get("activity"), data.get("busy")
        if type(editor) is not bool or type(activity) is not int or activity < 0 or not isinstance(busy, str):
            raise pi.PiProtocolError("pi did not report its native state")
        with self._lock:
            self._editor_busy, self._activity = editor, activity
            self._compacting = data.get("isCompacting") is True  # Probe-authoritative: no relayed end event needed.
        return data, history, reason

    def _reasons(self, data: dict, history_reason: str | None) -> list[str]:
        """A dialog, a user's shell command or no terminal at all: the extension refuses a prompt
        and a shutdown then, so neither sleep nor a task is admitted over it."""
        reasons = super()._reasons(data, history_reason)
        return [*reasons, data["busy"]] if data["busy"] else reasons

    def probe(self) -> dict:
        probe = super().probe()
        with self._lock:
            return dict(probe, interactive=True, activity=self._activity, editor_busy=self._editor_busy)

    def _event(self, kind, event: dict) -> None:
        """Relayed events are the extension's account of who is running: a local turn is never
        a task's, a lost session is a fault at once, and compaction is what Pi's state reports."""
        if kind == "session_changed":
            raise pi.PiProtocolError("pi switched sessions")
        if kind in ("compaction_start", "compaction_end"):
            return
        if kind in ("agent_start", "agent_end"):
            origin = event.get("origin")
            if origin not in ("mailbox", "local"):
                raise pi.PiProtocolError("pi native agent event has no origin")
            if origin == "local":
                return
        super()._event(kind, event)

    def _dialog(self, request: dict) -> None:
        """A dialog on the native terminal is the user's to answer; the worker never cancels it."""


__all__ = ["CONTROL_FD", "NativeDriver", "validate"]
validate = pi.validate
