"""Resident Cursor worker: one dedicated ``agent acp`` stdio child.

The driver owns the child's stdio through the shared ACP transport and nothing
else. ``validate`` allows only model selection and workspace trust; anything
that selects a session (``--resume``, ``--continue``), changes the approvals
(``--force``, ``--yolo``, ``--auto-review``, ``--sandbox``, ``--approve-mcps``)
or the listening surface is refused. The driver appends ``acp`` and starts the
child in its own session with the project as working directory, because Cursor
derives the project root and its commands from ``process.cwd()``.

A session is addressed by exact id only: ``open(None)`` creates one fresh
session and ``open(checkpoint)`` loads exactly ``checkpoint["session_id"]``.
Cursor does not echo a session id, so the driver confirms it through
``session/list``, which reports each session's directory. ``revision`` is
always a replay digest: ``session/load`` streams the stored conversation as
``session/update`` notifications before it answers and the driver digests
exactly that stream. After a settled turn the next probe loads the session
again, so a digest taken before sleep equals the one taken after wake, and a
wake requires the exact checkpoint revision. The live stream is never
digested: Cursor sends no message ids, tool call ids differ between a turn and
its replay, and text it prints for a failed run is not stored.

Idle is native. The ``session/prompt`` response is what Cursor sends when the
turn ends, and a probe is idle only when that response arrived for the last
prompt and no permission or other client request is outstanding. The client
approves nothing: permission requests are answered ``cancelled`` and any other
request with an error. The driver never calls ``authenticate``, which opens a
browser; an unauthenticated child is refused instead. A new prompt cancels a
pending one, so prompts are never overlapped.

``close`` is cooperative and refuses a running task: it closes stdin and
waits. A child that does not exit is left running and reported, never
signalled. ``destroy`` is the only path that signals, and only the process
group of a child whose pid and start time still match this driver's child.

Static evidence only: the Cursor Agent bundle 2026.07.23-e383d2b (``src/acp``).
No live session was run, so ``availability`` keeps the Provider blocked until
its replay and exit are proven at runtime.
"""
from __future__ import annotations

import hashlib
import json
import os
import re

from . import _acp

_SESSION_ID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
_DIGEST = re.compile(r"[0-9a-f]{64}")
_SESSION_FLAGS = frozenset({"-r", "--resume", "--continue"})
_APPROVAL_FLAGS = frozenset({"-f", "--force", "--yolo", "--auto-review", "--approve-mcps", "--sandbox"})
_VALUE_FLAGS = frozenset({"--model"})
_BOOL_FLAGS = frozenset({"--trust"})
_HISTORY = frozenset({"user_message_chunk", "agent_message_chunk", "agent_thought_chunk", "tool_call", "tool_call_update"})
_IGNORED = frozenset({"available_commands_update", "current_mode_update", "session_info_update", "config_option_update", "plan"})
_DOMAIN = b"ccb cursor acp history 1\n"
_LOAD_TIMEOUT = 30.0
_REQUEST_TIMEOUT = 15.0
_CANCEL_BUDGET = 10.0
_AUTH_REQUIRED = -32000


def validate(argv) -> None:
    """Refuse startup arguments that are not model selection or workspace
    trust; everything else selects a session, changes the approvals, the
    workspace or the server the worker depends on."""
    if not isinstance(argv, list) or not argv or any(not isinstance(part, str) or not part or "\x00" in part for part in argv):
        raise ValueError("cursor argv must be a non-empty list of non-empty strings")
    if "/" in argv[0] and not os.path.isabs(argv[0]):
        raise ValueError("cursor executable must be an absolute path or a command name")
    index = 1
    while index < len(argv):
        name, inline, value = argv[index].partition("=")
        if name in _SESSION_FLAGS:
            raise ValueError(f"cursor startup argument {name} selects a session")
        if name in _APPROVAL_FLAGS:
            raise ValueError(f"cursor startup argument {name} changes the approvals")
        if name in _BOOL_FLAGS and not inline:
            index += 1
            continue
        if name in _VALUE_FLAGS and (inline or index + 1 < len(argv)):
            if not inline:
                index += 1
                value = argv[index]
            if value.strip():
                index += 1
                continue
        break
    if index < len(argv):
        raise ValueError(f"cursor startup argument {argv[index].partition('=')[0]} is not supported by the resident worker")


def _text(content: object) -> str:
    return content["text"] if isinstance(content, dict) and content.get("type") == "text" and isinstance(content.get("text"), str) else ""


def _checkpoint(checkpoint: dict) -> dict:
    if not isinstance(checkpoint, dict) or not isinstance(checkpoint.get("session_id"), str) or not _SESSION_ID.fullmatch(checkpoint["session_id"]):
        raise ValueError("cursor checkpoint needs an exact native session id")
    revision = checkpoint.get("revision")
    if not isinstance(revision, str) or not _DIGEST.fullmatch(revision):
        raise ValueError("cursor checkpoint needs the revision of the exact native history")
    work_dir = checkpoint.get("cursor_work_dir")
    if work_dir is not None and not isinstance(work_dir, str):
        raise ValueError("cursor checkpoint work dir must be a path")
    return dict(checkpoint)


class _Replay:
    """The digest of one replay, fed in arrival order."""

    def __init__(self) -> None:
        self.digest = hashlib.sha256(_DOMAIN)
        self.tools: dict[str, list] = {}
        self.count = 0

    def add(self, entry: list) -> None:
        self.digest.update(json.dumps(entry, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("ascii"))
        self.digest.update(b"\n")
        self.count += 1

    def finish(self) -> str:
        for tool in self.tools.values():  # a call without an update is kept as replayed
            self.add(tool)
        return self.digest.hexdigest()


class _Task:
    __slots__ = ("segments", "current", "observed", "cancel_requested")

    def __init__(self) -> None:
        self.segments: list[str] = []  # assistant texts, separated by any other update
        self.current = -1
        self.observed = False
        self.cancel_requested = False


class Driver:
    """Owns one ``agent acp`` child for an agent's private home and directory."""

    def __init__(self, options: dict) -> None:
        cwd, env = _acp.launch(options, "cursor")
        argv = options["argv"]
        validate(argv)
        self._executable = _acp.executable(argv[0], env)
        self._args = list(argv[1:])
        self._cwd, self._env = cwd, env
        self._transport: _acp.Transport | None = None
        self._session: str | None = None
        self._expected: str | None = None
        self._revision = ""
        self._turns = 0
        self._dirty = False
        self._replay_state: _Replay | None = None
        self._task: _Task | None = None
        self._last_stop: str | None = None

    # -- lifecycle

    def open(self, checkpoint: dict | None = None) -> None:
        """Launch Cursor and wait until it loaded the checkpointed session with
        the exact checkpoint revision, or a fresh session only when ``checkpoint`` is ``None``."""
        if self._transport is not None and self._transport.live:
            raise RuntimeError("cursor_residency_already_open")
        resume = None if checkpoint is None else _checkpoint(checkpoint)
        if resume is not None and resume.get("cursor_work_dir") not in (None, os.path.realpath(self._cwd)):
            raise ValueError("cursor_residency_work_dir_mismatch")
        transport = self._transport = _acp.Transport("cursor", [self._executable, *self._args, "acp"], cwd=self._cwd,
                                                     env=self._env, on_notification=self._notification)
        with transport.lock:
            self._session = self._expected = None
            self._revision, self._turns, self._dirty = "", 0, False
            self._replay_state, self._task, self._last_stop = None, None, None
        try:
            hello = transport.start()
            capabilities = hello["agentCapabilities"]
            sessions = capabilities.get("sessionCapabilities")
            if (type(hello.get("protocolVersion")) is not int or hello["protocolVersion"] != 1
                    or capabilities.get("loadSession") is not True
                    or not isinstance(sessions, dict) or not isinstance(sessions.get("list"), dict)):
                raise RuntimeError("cursor_residency_agent_unsupported")
            if resume is None:
                session = self._call("session/new", {"cwd": self._cwd, "mcpServers": []}, _acp.START_BUDGET).get("sessionId")
                if not isinstance(session, str) or not _SESSION_ID.fullmatch(session):
                    raise RuntimeError("cursor_residency_protocol_invalid")
            else:
                session = resume["session_id"]
            with transport.lock:
                self._session = self._expected = session
            revision = self._replay()
            if resume is not None and revision != resume["revision"]:
                raise RuntimeError("cursor_residency_revision_mismatch")
            self._confirm(session)
        except BaseException:
            try:
                transport.close()
            except Exception as close_error:
                try:
                    transport.destroy()
                except Exception:
                    pass
                if transport.live:
                    raise RuntimeError("cursor_residency_open_failed_child_kept_running") from close_error
            raise

    def close(self) -> None:
        """Stop an idle child cooperatively and verify that it exited. A running
        task is refused with ``RuntimeError``; a child that does not cooperate
        is left running and reported with ``TimeoutError``."""
        transport = self._transport
        if transport is None:
            return
        with transport.lock:
            if self._task is not None and transport.live:
                raise RuntimeError("cursor_residency_busy")
        transport.close()

    def destroy(self) -> None:
        """Emergency teardown for final project shutdown: signal only the child
        this driver started, and only while its identity is intact."""
        if self._transport is not None:
            self._transport.destroy()

    # -- native state

    def probe(self) -> dict:
        """Native session identity, replayed history revision and strict idleness."""
        transport = self._require()
        with transport.lock:
            refresh = self._dirty and self._task is None
        if refresh:
            self._replay()
        with transport.lock:
            blocking = next((name for name, busy in (("task_running", self._task is not None),
                                                     ("approval_pending", transport.dialogs > 0)) if busy), "")
            return {"session_id": self._session, "revision": self._revision, "idle": not blocking,
                    "reason": blocking or ("fresh" if not self._turns and self._last_stop is None else "idle"),
                    "pid": transport.pid}

    def checkpoint(self) -> dict:
        """Extra native fields the supervisor merges with session_id and revision."""
        probe = self.probe()
        if not probe["idle"]:
            raise RuntimeError(f"cursor_residency_not_idle: {probe['reason']}")
        return {"cursor_work_dir": os.path.realpath(self._cwd)}

    # -- tasks

    def run(self, body: str, *, delivery_id: str, reply: bool) -> str:
        """Send one prompt and return the final assistant text once the native
        turn completed. ``reply`` only labels the task for the caller: every
        task waits for the same native completion."""
        if (not isinstance(body, str) or not body.strip() or not isinstance(delivery_id, str) or not delivery_id
                or type(reply) is not bool):
            raise ValueError("cursor run needs a body, a delivery id and a boolean reply")
        transport = self._require()
        with transport.lock:
            transport.wait(lambda: self._task is None, None, "busy")  # a new prompt would cancel a pending one
            if transport.closing:
                raise RuntimeError("cursor_residency_closing")
            task = self._task = _Task()
        try:
            result = self._call("session/prompt", {"sessionId": self._session, "prompt": [{"type": "text", "text": body}]})
        except BaseException:
            with transport.lock:
                self._forget(task)
            raise
        stop = result.get("stopReason")
        with transport.lock:
            self._last_stop = stop if isinstance(stop, str) else None
            text, observed = task.segments[-1] if task.segments else "", task.observed
            self._forget(task)
        if stop == "cancelled":
            raise RuntimeError("cursor_residency_task_cancelled")
        if stop != "end_turn":
            raise RuntimeError("cursor_residency_task_" + stop if isinstance(stop, str) and re.fullmatch(r"[a-z_]+", stop)
                               else "cursor_residency_protocol_invalid")
        if not observed:  # Cursor accepted the prompt and streamed nothing: no native turn ran.
            raise RuntimeError("cursor_residency_task_unconfirmed")
        return text

    def cancel(self) -> None:
        """Abort the current task only; a late cancel never reaches the next one."""
        transport = self._require()
        with transport.lock:
            task = self._task
        if task is None or task.cancel_requested:
            return
        with transport.lock:
            if self._task is not task:
                return
            task.cancel_requested = True
        transport.notify("session/cancel", {"sessionId": self._session})
        with transport.lock:
            transport.wait(lambda: self._task is not task, _CANCEL_BUDGET, "cancel_unconfirmed")

    # -- internals

    def _require(self) -> _acp.Transport:
        transport = self._transport
        if transport is None:
            raise ProcessLookupError("cursor_residency_not_running")
        return transport.require()

    def _forget(self, task: _Task) -> None:
        """Drop ``task`` when it is still the current one (caller holds the lock)."""
        if self._task is task:
            self._task = None
            self._transport.lock.notify_all()

    def _call(self, method: str, params: dict, timeout: float | None = None) -> dict:
        try:
            return self._transport.request(method, params, timeout)
        except _acp.Refused as exc:
            if exc.rpc == _AUTH_REQUIRED:
                raise RuntimeError("cursor_residency_auth_required") from None
            raise

    def _confirm(self, session: str) -> None:
        sessions = self._call("session/list", {"cwd": self._cwd}, _REQUEST_TIMEOUT).get("sessions")
        matches = [entry for entry in sessions if isinstance(entry, dict) and entry.get("sessionId") == session] \
            if isinstance(sessions, list) else []
        if len(matches) != 1:
            raise RuntimeError("cursor_residency_session_unavailable")
        work_dir = matches[0].get("cwd")
        if not isinstance(work_dir, str) or os.path.realpath(work_dir) != os.path.realpath(self._cwd):
            raise RuntimeError("cursor_residency_work_dir_mismatch")

    def _replay(self) -> str:
        """Load the session again and digest the history Cursor replays; a wake computes the same digest."""
        transport = self._require()
        with transport.lock:
            if self._task is not None:
                raise RuntimeError("cursor_residency_busy")
            replay = self._replay_state = _Replay()
        try:
            self._call("session/load", {"sessionId": self._session, "cwd": self._cwd, "mcpServers": []}, _LOAD_TIMEOUT)
        finally:
            with transport.lock:
                self._replay_state = None
        revision = replay.finish()
        with transport.lock:
            self._revision, self._turns, self._dirty = revision, replay.count, False
        return revision

    def _notification(self, method: str, params: object) -> None:
        """One agent notification (under the transport lock)."""
        if method != "session/update":
            return
        update = params.get("update") if isinstance(params, dict) else None
        if not isinstance(update, dict) or not isinstance(update.get("sessionUpdate"), str):
            raise RuntimeError("cursor_residency_protocol_invalid")
        if self._expected is not None and params.get("sessionId") != self._expected:
            raise RuntimeError("cursor_residency_session_mismatch")
        kind = update["sessionUpdate"]
        if self._replay_state is not None:
            self._replayed(self._replay_state, kind, update)
        elif self._task is not None:
            self._streamed(self._task, kind, update)
            self._dirty = self._dirty or kind in _HISTORY
        elif kind in _HISTORY:  # history outside a turn and a replay: the next probe replays again
            self._dirty = True

    @staticmethod
    def _replayed(replay: _Replay, kind: str, update: dict) -> None:
        content = update.get("content")
        if kind in ("user_message_chunk", "agent_message_chunk", "agent_thought_chunk"):
            text = _text(content)
            if text:
                replay.add([kind, text])
            elif isinstance(content, dict) and content.get("type") == "image" and isinstance(content.get("data"), str) and content["data"].isascii():
                replay.add([kind, "image", content.get("mimeType"), hashlib.sha256(content["data"].encode("ascii")).hexdigest()])
            else:
                raise RuntimeError("cursor_residency_protocol_invalid")
        elif kind == "tool_call":
            call_id = update.get("toolCallId")
            if not isinstance(call_id, str) or not call_id:
                raise RuntimeError("cursor_residency_protocol_invalid")
            replay.tools[call_id] = ["tool", update.get("title"), update.get("kind"), update.get("rawInput")]
        elif kind == "tool_call_update":
            tool = replay.tools.pop(update.get("toolCallId"), None) if isinstance(update.get("toolCallId"), str) else None
            if tool is None:
                raise RuntimeError("cursor_residency_protocol_invalid")
            replay.add(tool + [update.get("status"), update.get("content"), update.get("rawOutput"), update.get("locations")])
        elif kind not in _IGNORED:
            raise RuntimeError("cursor_residency_protocol_invalid")

    @staticmethod
    def _streamed(task: _Task, kind: str, update: dict) -> None:
        if kind == "agent_message_chunk":
            text = _text(update.get("content"))
            if task.current < 0:
                task.segments.append("")
                task.current = len(task.segments) - 1
            task.segments[task.current] += text
            task.observed = task.observed or bool(text)
        else:
            task.current = -1
            task.observed = task.observed or kind in _HISTORY


__all__ = ["Driver", "validate"]
