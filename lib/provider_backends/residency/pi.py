"""Resident upstream Pi worker: one dedicated ``pi --mode rpc`` stdio child.

The driver owns the child's stdio and nothing else. Pi's RPC mode is JSON
lines both ways: a command carries an ``id`` its ``response`` echoes, agent
events carry none. Flags that select another mode or session are refused by
``validate``; the driver appends ``--mode rpc`` and addresses a session only
by exact file path, because Pi resolves a bare ``--session <id>`` by prefix
match. A fresh session has no file until its first assistant message, so an
empty worker is never checkpointable.

A prompt response only acknowledges acceptance. One prompt can run several
``agent_start`` .. ``agent_end`` cycles: Pi auto-retries retryable errors with
backoff and compacts afterwards, and neither is visible in ``get_state``
while it waits. A task is complete only when an ``agent_end`` was followed by
a ``get_state`` reporting the agent idle and no retry, tool or extension
dialog is outstanding. Extension dialogs can never be answered by a
non-interactive worker and are cancelled at once, which denies confirmations.
Pi may also accept a prompt and run nothing, because an extension command or
input handler took it; such a task is rejected, never reported as a reply.

``close`` is cooperative and refuses a busy worker: it closes stdin and waits.
Pi exits on stdin EOF; a child that does not is left running and reported,
never signalled. ``destroy`` is the only path that signals. Stdout that ends
while the driver is not closing is a fault, whether or not the child exited:
every request and task in flight fails at once instead of outliving its budget.
Pi leads its own session, so its tool subprocesses share one process group;
that group is signalled only while the kernel confirms it still belongs to the
unreaped child this driver started.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import signal
import subprocess
import threading
import time
from pathlib import Path

_SESSION_DIR = "sessions"
_DIALOG_METHODS = frozenset({"select", "confirm", "input", "editor"})
# Extension state Pi or a fork may append when a session closes or opens. It
# is not conversation, so the revision must not change across sleep and wake.
_LIFECYCLE_MARKERS = frozenset({"session_exit", "session_activation"})
_SESSION_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
_OPTION_KEYS = frozenset({"provider", "actor", "cwd", "home", "state_dir", "argv", "env"})
_VALUE_FLAGS = frozenset({
    "--provider", "--model", "--api-key", "--system-prompt", "--append-system-prompt", "--models",
    "--tools", "-t", "--thinking", "--extension", "-e", "--skill", "--prompt-template", "--theme",
})
_BOOL_FLAGS = frozenset({
    "--no-tools", "-nt", "--no-builtin-tools", "-nbt", "--no-extensions", "-ne", "--no-skills", "-ns",
    "--no-prompt-templates", "-np", "--no-themes", "--no-context-files", "-nc", "--verbose", "--offline",
})
_START_BUDGET = 60.0
_REQUEST_TIMEOUT = 15.0
_CLOSE_BUDGET = 15.0
_DOMAIN = b"ccb pi history 1\n"


class PiTaskError(RuntimeError):
    """A prompt was not completed natively."""

    def __init__(self, reason: str, detail: str = "") -> None:
        super().__init__(f"pi task {reason}" + (f": {detail}" if detail else ""))
        self.reason = reason
        self.detail = detail


class PiProtocolError(RuntimeError):
    """The child broke the RPC contract or exited."""


def validate(argv) -> None:
    """Raise ``ValueError`` unless ``argv`` is a Pi executable followed only by
    documented startup flags that leave mode, session and lifetime to the
    worker. Pi forwards undocumented flags to extensions, so they are refused."""
    if not isinstance(argv, list) or not argv or any(
        not isinstance(arg, str) or not arg or "\x00" in arg or "\n" in arg for arg in argv
    ):
        raise ValueError("pi argv must be a non-empty list of non-empty strings")
    index = 1
    while index < len(argv):
        token = argv[index]
        if not token.startswith("-") or token == "--":
            raise ValueError(f"pi argument {token!r} is not a startup flag")
        if token in _VALUE_FLAGS:
            index += 1  # Pi takes the next token as the value whatever it looks like.
            if index >= len(argv):
                raise ValueError(f"pi flag {token} needs a value")
        elif token not in _BOOL_FLAGS:
            raise ValueError(f"pi flag {token!r} is incompatible with the resident worker")
        index += 1


def _executable(name: str, env: dict[str, str]) -> str:
    if os.sep in name:
        if not os.path.isabs(name):
            raise ValueError("pi executable must be absolute or a PATH name")
        candidates = [name]
    else:
        candidates = [os.path.join(part, name) for part in env.get("PATH", "").split(os.pathsep) if part]
    for candidate in candidates:
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    raise ValueError("pi executable not found")


def _directory(options: dict, key: str) -> Path:
    value = options[key]
    if not isinstance(value, str) or not value or "\x00" in value or not os.path.isabs(value):
        raise ValueError(f"pi driver option {key} must be an absolute path")
    path = Path(value)
    if not path.is_dir():
        raise ValueError(f"pi driver option {key} is not a directory")
    return path


def _process(pid: int) -> tuple[bytes, int, int, int]:
    """State, parent pid, process group and start time of a process."""
    with open(f"/proc/{pid}/stat", "rb") as stream:
        fields = stream.read().rsplit(b")", 1)[1].split()
    return fields[0], int(fields[1]), int(fields[2]), int(fields[19])


def _exited(proc: subprocess.Popen, timeout: float) -> bool:
    """True once the child has exited and is still unreaped, so its pid and
    process group cannot have been reused; False while it runs or once another
    caller has reaped it."""
    end = time.monotonic() + timeout
    while True:
        try:
            if os.waitid(os.P_PID, proc.pid, os.WEXITED | os.WNOWAIT | os.WNOHANG) is not None:
                return True
        except ChildProcessError:
            return False
        if time.monotonic() >= end:
            return False
        time.sleep(0.02)


def _signal_group(group: int, signal_number: int) -> None:
    try:
        os.killpg(group, signal_number)
    except ProcessLookupError:
        pass  # The group is already gone.


def _text_of(message: dict) -> str:
    content = message.get("content")
    if not isinstance(content, list):
        return ""
    return "".join(block["text"] for block in content
                   if isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str))


def _read_history(path: str) -> bytes:
    descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0))
    with os.fdopen(descriptor, "rb") as stream:
        return stream.read()


def _history(path: str, session_id: str) -> tuple[str, str]:
    """Return the revision and leaf of the on-disk transcript."""
    return _history_bytes(_read_history(path), session_id)


def _history_bytes(raw: bytes, session_id: str) -> tuple[str, str]:
    if not raw.endswith(b"\n"):
        raise ValueError("pi_history_partial")
    digest = hashlib.sha256(_DOMAIN)
    digest.update(session_id.encode("ascii"))
    digest.update(b"\n")
    ids: set[str] = set()
    leaf = ""
    for number, line in enumerate(raw.split(b"\n")[:-1]):
        entry = json.loads(line)
        if not isinstance(entry, dict):
            raise ValueError("pi_history_malformed")
        if number == 0:
            if entry.get("type") != "session" or entry.get("id") != session_id:
                raise ValueError("pi_session_header_mismatch")
            continue
        entry_id, parent = entry.get("id"), entry.get("parentId")
        if not isinstance(entry_id, str) or not entry_id or entry_id in ids or (parent is not None and parent not in ids):
            raise ValueError("pi_history_malformed")
        ids.add(entry_id)
        if entry.get("type") == "custom" and entry.get("customType") in _LIFECYCLE_MARKERS:
            continue
        leaf = entry_id  # The last conversation entry; lifecycle markers do not move it.
        digest.update(json.dumps(entry, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))
        digest.update(b"\n")
    return digest.hexdigest(), leaf


class _Waiter:
    __slots__ = ("event", "response", "callback")

    def __init__(self, callback=None) -> None:
        self.event = threading.Event()
        self.response = None
        self.callback = callback


class _Task:
    __slots__ = ("delivery_id", "started", "ended", "messages", "cancel_requested", "settled", "baseline")

    def __init__(self, delivery_id: str) -> None:
        self.delivery_id = delivery_id
        self.ended = False
        self.started = False
        self.baseline = 0
        self.messages: list = []
        self.cancel_requested = False
        self.settled: tuple[str, str] | None = None


class Driver:
    """Owns one ``pi --mode rpc`` child for an agent's private home and state.

    The transport is a template: ``_argv``, ``_launch``, ``_started``, ``_lines``,
    ``_send_line`` and ``_stop`` are what a subclass replaces to reach the same
    child another way; everything above them is one verified driver.
    """

    _input = "stdin"  # where commands go
    _output = "stdout"  # where events come from
    _ignored = "pi child ignored stdin EOF"

    def __init__(self, options: dict) -> None:
        if not isinstance(options, dict) or set(options) != _OPTION_KEYS:
            raise ValueError("pi driver options must be exactly " + ", ".join(sorted(_OPTION_KEYS)))
        if options["provider"] != "pi" or not isinstance(options["actor"], str) or not options["actor"].strip():
            raise ValueError("pi driver requires provider 'pi' and an actor")
        self._cwd = _directory(options, "cwd")
        self._home = _directory(options, "home")
        sessions = _directory(options, "state_dir") / _SESSION_DIR
        argv = options["argv"]
        validate(argv)
        env = options["env"]
        if not isinstance(env, dict) or any(
            not isinstance(key, str) or not key or "\x00" in key or not isinstance(value, str) or "\x00" in value
            for key, value in env.items()
        ):
            raise ValueError("pi driver env must map non-empty names to strings")
        self._executable = _executable(argv[0], env)
        self._args = list(argv[1:])
        # Pi reads its agent dir and default session dir from these. The worker
        # owns both, so a private environment may only agree with it.
        owned = {"PI_CODING_AGENT_DIR": str(self._home), "PI_CODING_AGENT_SESSION_DIR": str(sessions), "HOME": str(self._home)}
        for key, value in owned.items():
            if key in env and env[key] != value:
                raise ValueError(f"pi driver env {key} conflicts with the worker's {key}")
        self._env = dict(env, **owned)
        self._sessions = str(sessions)
        self._lock = threading.Condition()
        self._io = threading.RLock()
        self._proc = None
        self._reader = None
        self._born = 0
        self._closing = False
        self._requests: dict[str, _Waiter] = {}
        self._task: _Task | None = None
        self._fault: Exception | None = None
        self._seq = 0
        self._tools: set[str] = set()
        self._dialogs: set[str] = set()
        self._retry = False
        self._compacting = False
        self._session_id = ""
        self._session_path = ""
        self._cached = None

    # -- lifecycle ---------------------------------------------------------

    def open(self, checkpoint: dict | None = None) -> None:
        """Launch Pi and wait until it reports exactly the checkpointed session
        and revision, or a fresh session only when ``checkpoint`` is ``None``."""
        with self._lock:
            if self._proc is not None:
                raise RuntimeError("pi driver is already open")
        resume = None if checkpoint is None else self._resume_target(checkpoint)
        try:
            proc = self._launch(self._argv(resume), self._env)
        except OSError as exc:
            raise RuntimeError("pi could not be started") from exc
        with self._lock:
            self._proc = proc
            self._born = _process(proc.pid)[3]  # Provably the child this driver started, ready or not.
            self._fault = None
            self._closing = False
            self._requests = {}
            self._task = None
            self._seq = 0
            self._tools, self._dialogs = set(), set()
            self._retry = self._compacting = False
            self._session_id = self._session_path = ""
            self._cached = None
            self._reader = threading.Thread(target=self._read_stdout, args=(proc,), daemon=True)
            self._reader.start()
        try:
            self._started(proc)
            response = self._request(_START_BUDGET, type="get_state")
            data = response.get("data")
            if response.get("success") is not True or not isinstance(data, dict):
                raise PiProtocolError("pi did not report its session")
            session_id, session_path = data.get("sessionId"), data.get("sessionFile")
            if not isinstance(session_id, str) or not _SESSION_ID.fullmatch(session_id) or not isinstance(session_path, str):
                raise PiProtocolError("pi reported no session")
            if resume:
                if (session_id, session_path) != resume:
                    raise ValueError("pi_session_mismatch")
            elif (os.path.dirname(session_path) != self._sessions
                  or not os.path.basename(session_path).endswith(f"_{session_id}.jsonl")):
                raise PiProtocolError("pi reported a session file outside the worker's session dir")
            elif os.path.lexists(session_path):
                raise PiProtocolError("pi resumed an existing session instead of starting a fresh one")
            with self._lock:
                self._session_id, self._session_path = session_id, session_path
        except BaseException as exc:
            try:
                self.close()
            except Exception as close_error:
                raise RuntimeError("pi child kept running after a failed open") from close_error
            if isinstance(exc, ProcessLookupError):
                raise PiProtocolError(f"pi exited with code {proc.returncode} before it was ready") from None
            raise

    def _argv(self, resume) -> list[str]:
        argv = [self._executable, *self._args, "--mode", "rpc", "--session-dir", self._sessions]
        if resume:
            argv += ["--session", resume[1]]
        return argv

    def _launch(self, argv, env) -> subprocess.Popen:
        return subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                cwd=str(self._cwd), env=env, start_new_session=True)

    def close(self) -> None:
        """Stop an idle worker cooperatively and verify that it exited. A busy
        worker is refused with ``RuntimeError``; a child that does not
        cooperate is left running and reported with ``TimeoutError``."""
        proc = self._proc
        if proc is None:
            return
        if self._task is not None and proc.poll() is None and self._fault is None:
            raise RuntimeError("pi worker is busy: close needs an idle worker")
        with self._lock:
            self._closing = True
        self._stop(proc)
        try:
            proc.wait(timeout=_CLOSE_BUDGET)
        except subprocess.TimeoutExpired:
            raise TimeoutError(self._ignored) from None
        self._reader.join(timeout=_CLOSE_BUDGET)
        with self._lock:
            if self._proc is proc:
                self._proc = None
            self._task = None

    def _stop(self, proc) -> None:
        """Ask an idle child to end; one that keeps running is reported by ``close``."""
        with self._io:
            try:
                proc.stdin.close()
            except OSError:
                pass

    def destroy(self) -> None:
        """Emergency teardown for final project shutdown: signal the process
        group of the child this driver started, so tool subprocesses cannot
        outlive it. The kernel must prove before every signal that the group
        is still that child's, and the child is reaped only after the last
        one. ``close`` never signals."""
        proc = self._proc
        if proc is None:
            return
        with self._lock:  # Keeps concurrent callers from reaping the leader early.
            identity = (os.getpid(), proc.pid, self._born)
            sent = None
            for signal_number in (signal.SIGTERM, signal.SIGKILL):
                if proc.returncode is not None:
                    break  # This driver already reaped it.
                try:
                    state, parent, group, born = _process(proc.pid)
                except FileNotFoundError:
                    break  # Gone and reaped elsewhere.
                if (parent, group, born) != identity:
                    raise ProcessLookupError("pi child identity changed")
                if state in (b"Z", b"X"):
                    break
                _signal_group(proc.pid, signal_number)
                sent = signal_number
                if _exited(proc, _CLOSE_BUDGET):
                    break
            if sent != signal.SIGKILL and _exited(proc, 0):
                # The unreaped leader still reserves the group id.
                _signal_group(proc.pid, signal.SIGKILL)  # Tool children that outlived it.
        self._reader.join(timeout=_CLOSE_BUDGET)
        proc.wait(timeout=_CLOSE_BUDGET)  # Reaps the leader; no signal follows it.
        with self._lock:
            if self._proc is proc:
                self._proc = None

    def _resume_target(self, checkpoint: dict) -> tuple[str, str]:
        """The exact session and revision a checkpoint names. Other keys, such
        as the supervisor's own, are ignored."""
        if not isinstance(checkpoint, dict):
            raise ValueError("pi checkpoint must be a dict")
        session_id, path, revision = (checkpoint.get(key) for key in ("session_id", "session_path", "revision"))
        if not isinstance(session_id, str) or not _SESSION_ID.fullmatch(session_id):
            raise ValueError("pi checkpoint session_id is invalid")
        if not isinstance(path, str) or not os.path.isabs(path) or str(Path(path)) != path or ".." in Path(path).parts:
            raise ValueError("pi checkpoint session_path is invalid")
        name = os.path.basename(path)
        if (os.path.dirname(path) != self._sessions or os.path.islink(self._sessions) or os.path.islink(path)
                or not (name == f"{session_id}.jsonl" or name.endswith(f"_{session_id}.jsonl"))):
            raise ValueError("pi checkpoint session_path is outside the worker's session dir")
        if not os.path.isfile(path):
            raise ValueError("pi_session_file_missing")
        if not isinstance(revision, str):
            raise ValueError("pi checkpoint revision is required")
        with open(path, "rb") as stream:
            header = json.loads(stream.readline())
        recorded_cwd = header.get("cwd") if isinstance(header, dict) else None
        if not isinstance(recorded_cwd, str) or os.path.realpath(recorded_cwd) != os.path.realpath(self._cwd):
            raise ValueError("pi_session_work_dir_mismatch")
        if _history(path, session_id)[0] != revision:
            raise ValueError("pi_revision_mismatch")
        return session_id, path

    # -- observation -------------------------------------------------------

    def probe(self) -> dict:
        """Native session identity, transcript revision and strict idleness."""
        data, history, history_reason = self._observe()
        reasons = self._reasons(data, history_reason)
        with self._lock:
            session_id, session_path = self._session_id, self._session_path
        if history is None:  # Pi writes the file with the first assistant message.
            history = hashlib.sha256(_DOMAIN + session_id.encode("ascii") + b"\n").hexdigest(), ""
        return {"session_id": session_id, "revision": history[0], "idle": not reasons,
                "reason": reasons[0] if reasons else "idle", "pid": self._proc.pid,
                "session_path": session_path, "leaf_id": history[1]}

    def checkpoint(self) -> dict:
        """Extra native fields the supervisor merges with session_id and revision."""
        data, history, history_reason = self._observe()
        if history is None:
            raise ValueError(f"pi_session_not_durable: {history_reason}")
        reasons = self._reasons(data, history_reason)
        if reasons:
            raise RuntimeError(f"pi worker is not idle: {reasons[0]}")
        with self._lock:
            return {"session_path": self._session_path, "leaf_id": history[1], "revision": history[0]}

    def _reasons(self, data: dict, history_reason: str | None) -> list[str]:
        """Native activity. Anything but an explicit "no" counts, so an unknown
        value is never idle."""
        reasons = []
        for value, reason in ((data.get("isStreaming"), "streaming"), (data.get("isCompacting"), "compacting")):
            if value is not False:
                reasons.append(reason)
        if type(data.get("pendingMessageCount")) is not int or data.get("pendingMessageCount"):
            reasons.append("pending_messages")
        with self._lock:
            reasons += [reason for reason, busy in (
                ("auto_retry", self._retry), ("tool_running", self._tools), ("extension_dialog", self._dialogs),
                ("compacting", self._compacting), ("task_in_flight", self._task is not None),
                ("history_unstable", history_reason == "history_unstable"),
            ) if busy]
        return reasons

    def _observe(self) -> tuple[dict, tuple[str, str] | None, str | None]:
        response = self._request(type="get_state")
        data = response.get("data")
        if response.get("success") is not True or not isinstance(data, dict):
            raise PiProtocolError("pi did not report its state")
        self._check_session(data)
        with self._lock:
            path, session_id, cached = self._session_path, self._session_id, self._cached
        try:
            info = os.stat(path)
        except FileNotFoundError:
            return data, None, "history_unwritten"
        key = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)
        if cached is not None and cached[0] == key:
            return data, cached[1], None
        try:
            history = _history(path, session_id)
        except ValueError:
            return data, None, "history_unstable"
        with self._lock:
            self._cached = (key, history)
        return data, history, None

    def _check_session(self, data: dict) -> None:
        with self._lock:
            expected = (self._session_id, self._session_path)
        if (data.get("sessionId"), data.get("sessionFile")) != expected:
            raise self._fail(PiProtocolError("pi switched sessions"))

    def _message_count(self) -> int:
        response = self._request(type="get_state")
        data = response.get("data")
        count = data.get("messageCount") if response.get("success") is True and isinstance(data, dict) else None
        if type(count) is not int:
            raise PiProtocolError("pi did not report its message count")
        self._check_session(data)
        return count

    # -- tasks -------------------------------------------------------------

    def run(self, body: str, *, delivery_id: str, reply: bool) -> str:
        """Send one prompt and return the final assistant text once the native
        turn completed. ``reply`` only labels the task for the caller: every
        task waits for the same native completion."""
        if not isinstance(body, str) or not isinstance(delivery_id, str):
            raise ValueError("pi run needs a body and a delivery id")
        proc = self._require()
        baseline = self._message_count()
        with self._lock:
            self._wait(lambda: self._task is None, None, None)  # One task at a time.
            if self._closing:
                raise RuntimeError("pi driver is closing")
            task = _Task(delivery_id)
            task.baseline = baseline
            self._task = task
            self._seq += 1
            self._requests[str(self._seq)] = _Waiter(self._accepted)
            command_id = str(self._seq)
        self._send({"type": "prompt", "message": body}, command_id)
        with self._lock:
            while task.settled is None:
                if proc.poll() is not None:
                    raise self._fail(PiProtocolError("pi exited during a task"))
                self._wait(lambda: task.settled is not None, 0.5, None)
            outcome, detail = task.settled
        if outcome != "complete":
            raise PiTaskError(outcome, detail)
        return detail

    def cancel(self) -> None:
        """Abort the current task only; a late cancel never reaches the next one."""
        self._require()
        with self._lock:
            task = self._task
        if task is None or task.cancel_requested:
            return
        with self._io, self._lock:
            if self._task is not task or task.settled is not None:
                return
            task.cancel_requested = True
            self._seq += 1
            command_id = str(self._seq)
            self._requests[command_id] = _Waiter(self._aborted)
            try:
                self._write({"type": "abort"}, command_id)
            except (OSError, ValueError):
                raise self._fail(PiProtocolError(f"pi {self._input} closed"))

    def _accepted(self, response: dict) -> None:
        with self._lock:
            task = self._task
            if task is not None and response.get("success") is not True:
                self._settle(task, ("rejected", str(response.get("error") or "prompt rejected")))
        self._settle_check()

    def _aborted(self, response: dict) -> None:
        with self._lock:
            task = self._task
            if task is not None and response.get("success") is not True:
                self._settle(task, ("abort_rejected", str(response.get("error") or "")))
        self._settle_check()

    def _settle_check(self) -> None:
        """Ask Pi whether the agent is really idle; only stdout order proves it."""
        with self._lock:
            if self._fault is not None:
                return
            self._seq += 1
            command_id = str(self._seq)
            self._requests[command_id] = _Waiter(self._settled)
        try:
            self._write({"type": "get_state"}, command_id)
        except (OSError, ValueError):
            raise self._fail(PiProtocolError(f"pi {self._input} closed"))

    def _settled(self, response: dict) -> None:
        data = response.get("data")
        if response.get("success") is not True or not isinstance(data, dict):
            raise self._fail(PiProtocolError("pi did not report its state after a task"))
        self._check_session(data)
        with self._lock:
            task = self._task
            self._compacting = data.get("isCompacting") is True
            count = data.get("messageCount")
            if task is None or data.get("isStreaming") is not False or self._retry:
                return
            if task.cancel_requested:
                self._settle(task, ("cancelled", "aborted"))
            elif not (task.started or task.ended or type(count) is int and count != task.baseline):
                self._settle(task, ("no_agent_turn", "pi accepted the prompt without an agent run"))
            elif task.ended:  # A run that began always reports agent_end.
                message = next((m for m in reversed(task.messages) if isinstance(m, dict) and m.get("role") == "assistant"), None)
                if message is None:
                    self._settle(task, ("no_agent_turn", "the agent run ended without an assistant message"))
                elif message.get("stopReason") in ("stop", "length"):
                    self._settle(task, ("complete", _text_of(message)))
                else:
                    self._settle(task, (str(message.get("stopReason") or "unterminated"), str(message.get("errorMessage") or "")))

    def _settle(self, task: _Task, result: tuple[str, str]) -> None:
        task.settled = result
        if self._task is task:
            self._task = None
        self._lock.notify_all()

    # -- transport ---------------------------------------------------------

    def _require(self) -> subprocess.Popen:
        with self._lock:
            if self._fault is not None:
                raise self._fault
            if self._proc is None or self._proc.poll() is not None:
                raise ProcessLookupError("pi worker is not running")
            return self._proc

    def _wait(self, done, timeout: float | None, message: str | None) -> None:
        """Wait under the lock until ``done()``; a fault always ends the wait."""
        end = None if timeout is None else time.monotonic() + timeout
        while not done():
            if self._fault is not None:
                raise self._fault
            if end is not None and time.monotonic() >= end:
                if message is None:
                    return
                raise TimeoutError(message)
            self._lock.wait(0.1)

    def _request(self, timeout: float = _REQUEST_TIMEOUT, **command) -> dict:
        proc = self._require()
        with self._lock:
            self._seq += 1
            command_id = str(self._seq)
            waiter = _Waiter()
            self._requests[command_id] = waiter
        self._send(command, command_id)
        if not waiter.event.wait(timeout):
            with self._lock:
                self._requests.pop(command_id, None)
            if proc.poll() is not None:
                raise self._fault or PiProtocolError("pi exited")
            raise TimeoutError(f"pi {command['type']} timed out")
        if waiter.response is None:
            raise self._fault
        return waiter.response

    def _send(self, command: dict, command_id: str) -> None:
        try:
            self._write(command, command_id)
        except (OSError, ValueError):
            with self._lock:
                self._requests.pop(command_id, None)
            raise self._fail(PiProtocolError(f"pi {self._input} closed"))

    def _write(self, command: dict, command_id: str) -> None:
        line = (json.dumps(dict(command, id=command_id), ensure_ascii=False) + "\n").encode("utf-8")
        with self._io:
            self._send_line(line)

    def _send_line(self, line: bytes) -> None:
        self._proc.stdin.write(line)
        self._proc.stdin.flush()

    def _fail(self, fault: Exception) -> Exception:
        with self._lock:
            if self._fault is None:
                self._fault = fault
            for waiter in self._requests.values():
                waiter.event.set()
            self._requests.clear()
            self._lock.notify_all()
            return self._fault

    def _started(self, proc) -> None:
        """What runs beside the reader before Pi is asked anything."""
        if proc.stderr is not None:
            threading.Thread(target=self._drain_stderr, args=(proc.stderr,), daemon=True).start()

    def _lines(self, proc):
        """Pi's event stream, one raw line at a time; its end is Pi's end."""
        return proc.stdout

    def _read_stdout(self, proc: subprocess.Popen) -> None:
        try:
            for raw in self._lines(proc):
                if self._proc is not proc:
                    return  # A new child owns the driver; nothing of this one counts.
                try:
                    event = json.loads(raw.rstrip(b"\r\n").decode("utf-8"))
                except ValueError:
                    raise PiProtocolError(f"pi wrote a non-JSON line to {self._output}") from None
                if not isinstance(event, dict):
                    raise PiProtocolError(f"pi wrote a non-object line to {self._output}")
                kind = event.get("type")
                if kind == "response":
                    self._response(event)
                elif kind == "extension_ui_request":
                    self._dialog(event)
                else:
                    self._event(kind, event)
        except Exception as exc:
            with self._lock:  # The lock is reentrant: the verdict and the fault are one step.
                if self._proc is proc:  # A reader of a child the driver no longer owns faults nothing.
                    self._fail(exc if isinstance(exc, PiProtocolError) else PiProtocolError(f"pi {self._output} closed"))
            return
        with self._lock:
            if self._proc is proc and (not self._closing or self._requests):
                # Cooperative EOF is expected only after all answers, including shutdown.
                self._fail(PiProtocolError(f"pi {self._output} closed"))

    def _response(self, response: dict) -> None:
        with self._lock:
            waiter = self._requests.pop(response["id"], None) if isinstance(response.get("id"), str) else None
        if waiter is None:
            if response.get("id") is None:
                self._fail(PiProtocolError("pi rejected a worker command"))
            return
        if waiter.callback is not None:
            waiter.callback(response)
        waiter.response = response
        waiter.event.set()

    def _dialog(self, request: dict) -> None:
        """No user sits at a mailbox worker: refuse every extension dialog now."""
        request_id = request.get("id")
        if not isinstance(request_id, str) or not request_id:
            raise PiProtocolError("pi extension dialog has no id")
        if request.get("method") not in _DIALOG_METHODS:
            return
        with self._lock:
            self._dialogs.add(request_id)
        try:
            self._write({"type": "extension_ui_response", "id": request_id, "cancelled": True}, request_id)
        finally:
            with self._lock:
                self._dialogs.discard(request_id)

    def _event(self, kind, event: dict) -> None:
        check = False
        with self._lock:
            task = self._task
            if kind == "agent_start" and task is not None:
                task.started, task.ended = True, False
            elif kind == "agent_end" and task is not None:
                if not isinstance(event.get("messages"), list):
                    raise PiProtocolError("pi agent_end has no messages")
                task.ended, task.messages = True, event["messages"]
                check = True
            elif kind in ("tool_execution_start", "tool_execution_end"):
                if not isinstance(event.get("toolCallId"), str):
                    raise PiProtocolError("pi tool event has no call id")
                (self._tools.add if kind == "tool_execution_start" else self._tools.discard)(event["toolCallId"])
            elif kind == "auto_retry_start":
                self._retry = True
            elif kind == "auto_retry_end":
                self._retry = False
                check = task is not None and task.ended
            elif kind == "compaction_start":
                self._compacting = True
            elif kind == "compaction_end":
                self._compacting = False
        if check:
            self._settle_check()

    @staticmethod
    def _drain_stderr(stream) -> None:
        # Pi redirects console output and diagnostics to stderr. Drain it so the
        # child never blocks; payloads are never kept or logged.
        try:
            while stream.read(65536):
                pass
        except OSError:
            pass


__all__ = ["Driver", "PiProtocolError", "PiTaskError", "validate"]
