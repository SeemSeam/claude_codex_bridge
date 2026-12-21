"""Resident OpenCode worker: one dedicated ``opencode acp`` stdio child.

The driver owns the child's stdio and nothing else. OpenCode's ACP mode is
JSON-RPC 2.0, one object per line. ``validate`` refuses startup arguments that
select, continue or fork a session, attach to a running server, change the
listening surface or approve tools; the driver appends ``acp --cwd <dir>`` and
starts the process in its own session, so no shared or user-owned server is
ever contacted. A session is addressed by exact id only: ``open(None)``
creates one fresh session and ``open(checkpoint)`` loads exactly
``checkpoint["session_id"]``. Neither response echoes the id, so the driver
confirms the session through ``session/list`` (which reports each session's
directory) before it reports ready and again before every prompt, and on
resume additionally requires every replayed notification and the replayed
history digest to match the checkpoint.

``revision`` digests the history exactly as OpenCode replays it on
``session/load``. Live notifications are streamed as deltas while a replay
merges them per message and omits intermediate tool states, so the driver
never digests the live stream: once a turn settles it replays the session and
digests that, which keeps a digest taken before sleep equal to the one taken
after wake.

Idle is native. The ``session/prompt`` response is what OpenCode sends when
the session becomes idle, and a probe is idle only when that response arrived
for the last prompt, no tool call is unsettled and no approval or other client
request is outstanding. Every task, whether or not the caller wants the
reply, returns only after that response. OpenCode queues a second prompt on
a busy session and cancels it together with the first, so prompts are never
overlapped and ``close`` refuses to hibernate a worker with a task in flight.

The client approves nothing. Permission requests are answered ``cancelled``,
which OpenCode treats as a rejection; any other interactive request is refused
with a JSON-RPC error. OpenCode's built-in agents allow in-project bash and
edits without asking, so the driver only starts when the config the child
loads pins every side-effecting tool to ``ask``/``deny`` for the agent it runs
(``_approvals``); the private config must provide that profile.

``close`` is cooperative and aborts nothing: it refuses while a task is in
flight, closes stdin and waits.
OpenCode exits on stdin EOF; a child that does not is left running and
reported, never signalled. ``destroy`` is the only path that signals, and only
a child whose pid and start time still match this driver's ``Popen``.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import threading
import time

_SESSION_ID = re.compile(r"ses_[A-Za-z0-9]{8,128}")
_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_OPTION_KEYS = frozenset({"provider", "actor", "cwd", "home", "state_dir", "argv", "env"})
# Tools with side effects or reach beyond the project directory. OpenCode's
# built-in agents allow them in-project without asking.
_APPROVALS = ("bash", "edit", "webfetch", "websearch", "external_directory", "doom_loop", "task", "question")
_SESSION_FLAGS = frozenset({"-s", "--session", "-c", "--continue", "--fork", "--prompt"})
_BOOL_FLAGS = frozenset({"--pure", "--print-logs"})
_VALUE_FLAGS = frozenset({"-m", "--model", "--agent", "--log-level"})
_LOG_LEVELS = frozenset({"DEBUG", "INFO", "WARN", "ERROR"})
_SETTLED = frozenset({"completed", "failed"})
_CLIENT = {"protocolVersion": 1, "clientCapabilities": {"fs": {"readTextFile": False, "writeTextFile": False}, "terminal": False}}
_START_BUDGET = 60.0
_REQUEST_TIMEOUT = 15.0
_CLOSE_BUDGET = 15.0
_CANCEL_BUDGET = 10.0
_LINE_LIMIT = 64 * 1024 * 1024
_DOMAIN = b"ccb opencode history 1\n"


def validate(argv) -> None:
    """Refuse startup arguments that are not plain model, agent, logging or
    plugin selection; everything else changes the session, the server or the
    approvals the worker depends on."""
    if not isinstance(argv, list) or not argv or any(not isinstance(part, str) or not part or "\x00" in part for part in argv):
        raise ValueError("opencode argv must be a non-empty list of non-empty strings")
    if "/" in argv[0] and not os.path.isabs(argv[0]):
        raise ValueError("opencode executable must be an absolute path or a command name")
    index = 1
    while index < len(argv):
        name, inline, value = argv[index].partition("=")
        if name in _SESSION_FLAGS:
            raise ValueError(f"opencode startup argument {name} selects a session")
        if name in _BOOL_FLAGS and not inline:
            index += 1
            continue
        if name in _VALUE_FLAGS and (inline or index + 1 < len(argv)):
            if not inline:
                index += 1
                value = argv[index]
            if name == "--log-level" and value not in _LOG_LEVELS:
                break
            index += 1
            continue
        break
    if index < len(argv):
        raise ValueError(f"opencode startup argument {argv[index].partition('=')[0]} is not supported by the resident worker")


def _executable(name: str, env: dict[str, str]) -> str:
    if "/" not in name:
        name = shutil.which(name, path=env.get("PATH") or os.defpath) or ""
    if not (os.path.isabs(name) and os.path.isfile(name) and os.access(name, os.X_OK)):
        raise ValueError("opencode executable is not an executable file")
    return name


def _directory(options: dict, key: str) -> str:
    value = options[key]
    if not isinstance(value, str) or not value or "\x00" in value or not os.path.isabs(value):
        raise ValueError(f"opencode driver option {key} must be an absolute path")
    if not os.path.isdir(value):
        raise ValueError(f"opencode driver option {key} is not a directory")
    return value


def _agent(argv: list) -> str:
    for index, part in enumerate(argv):
        if part.startswith("--agent="):
            return part.partition("=")[2]
        if part == "--agent" and index + 1 < len(argv):
            return argv[index + 1]
    return "build"


def _reject_constant(name: str) -> None:
    raise ValueError(f"config contains {name}")


def _json(text: str) -> object:
    """Parse JSON or JSONC (comments and trailing commas), as OpenCode does."""
    kept, index, length, quoted = [], 0, len(text), False
    while index < length:
        char = text[index]
        if quoted:
            kept.append(char)
            if char == "\\" and index + 1 < length:
                index += 1
                kept.append(text[index])
            elif char == '"':
                quoted = False
        elif char == '"':
            quoted = True
            kept.append(char)
        elif text.startswith("//", index):
            index = text.find("\n", index)
            if index < 0:
                break
        elif text.startswith("/*", index):
            index = text.find("*/", index + 2)
            if index < 0:
                raise ValueError("config has an unterminated comment")
            index += 1
        else:
            kept.append(char)
        index += 1
    stripped = re.sub(r",(?=\s*[}\]])", "", "".join(kept))
    return json.loads(stripped, parse_constant=_reject_constant)


def _object(value: object) -> dict:
    if not isinstance(value, dict):
        raise ValueError("opencode config must be an object")
    return value


def _merge(base: dict, extra: dict) -> dict:
    result = dict(base)
    for key, value in extra.items():
        result[key] = _merge(result[key], value) if isinstance(result.get(key), dict) and isinstance(value, dict) else value
    return result


def _config_paths(env: dict[str, str], cwd: str) -> list[str]:
    config = env.get("XDG_CONFIG_HOME") or os.path.join(env["HOME"], ".config")
    paths = [os.path.join(config, "opencode", name) for name in ("config.json", "opencode.json", "opencode.jsonc")]
    if env.get("OPENCODE_CONFIG"):
        paths.append(env["OPENCODE_CONFIG"])
    directory = os.path.normpath(cwd)
    while True:
        paths += [os.path.join(directory, ".opencode", name) for name in ("opencode.json", "opencode.jsonc")]
        paths += [os.path.join(directory, name) for name in ("opencode.json", "opencode.jsonc")]
        parent = os.path.dirname(directory)
        if parent == directory:
            return paths
        directory = parent


def _asks(rules: dict, tool: str) -> bool:
    rule = rules.get(tool, rules.get("*"))
    if isinstance(rule, str):
        return rule in ("ask", "deny")
    # Pattern rules may allow-list commands explicitly; they must still ask for the rest.
    return isinstance(rule, dict) and rule.get("*") in ("ask", "deny") and all(
        isinstance(action, str) and action in ("ask", "allow", "deny") for action in rule.values())


def _allows(rules: dict, tool: str) -> bool:
    rule = rules.get(tool, rules.get("*"))
    return rule == "allow" or isinstance(rule, dict) and "allow" in rule.values()


def _approvals(env: dict[str, str], cwd: str, agent: str) -> None:
    """Require the config the child loads to ask before every side-effecting
    tool for ``agent``. Built-in agent defaults allow them, so the agent's own
    profile must be pinned; a top-level or project rule that allows one of
    these tools again is refused because the merge order is not observable."""
    config: dict = {}
    for path in _config_paths(env, cwd):
        if os.path.isfile(path):
            with open(path, encoding="utf-8") as stream:
                config = _merge(config, _object(_json(stream.read())))
    for name, key in (("OPENCODE_CONFIG_CONTENT", None), ("OPENCODE_PERMISSION", "permission")):
        if env.get(name):
            value = _object(_json(env[name]))
            config = _merge(config, value if key is None else {key: value})
    if "extends" in config:
        raise ValueError("opencode_residency_permissions_unpinned: config extends another config")
    agents = config.get("agent")
    entry = agents.get(agent) if isinstance(agents, dict) else None
    profile = entry.get("permission") if isinstance(entry, dict) else None
    rules = config.get("permission", {})
    if (not isinstance(profile, dict) or not isinstance(rules, dict)
            or not all(_asks(profile, tool) and not _allows(rules, tool) for tool in _APPROVALS)):
        raise ValueError(f"opencode_residency_permissions_unpinned: agent '{agent}' must ask before {', '.join(_APPROVALS)}")


def _start_time(pid: int) -> int:
    with open(f"/proc/{pid}/stat", "rb") as stream:
        fields = stream.read().rsplit(b")", 1)[1].split()
    if fields[0] in (b"Z", b"X"):
        raise ProcessLookupError
    return int(fields[19])


def _text(content: object) -> str:
    return content["text"] if isinstance(content, dict) and content.get("type") == "text" and isinstance(content.get("text"), str) else ""


def _digest(entries: dict) -> str:
    digest = hashlib.sha256(_DOMAIN)
    for entry in entries.values():
        digest.update(json.dumps(entry, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("ascii"))
        digest.update(b"\n")
    return digest.hexdigest()


def _checkpoint(checkpoint: dict) -> dict:
    if not isinstance(checkpoint, dict) or not isinstance(checkpoint.get("session_id"), str) or not _SESSION_ID.fullmatch(checkpoint["session_id"]):
        raise ValueError("opencode checkpoint needs an exact native session id")
    if not isinstance(checkpoint.get("revision"), str) or not checkpoint["revision"]:
        raise ValueError("opencode checkpoint must carry the exact history revision")
    work_dir = checkpoint.get("opencode_work_dir")
    if work_dir is not None and not isinstance(work_dir, str):
        raise ValueError("opencode checkpoint work dir must be a path")
    return dict(checkpoint)


class _Task:
    def __init__(self, body: str, request_id: int, before: int) -> None:
        self.body = body
        self.request_id = request_id
        self.texts: dict[str, str] = {}
        self.echo = False  # a live user chunk; OpenCode 1.19 sends none, so this is diagnostic only
        self.sent_at = 0.0
        self.before = before
        self.settled = False
        self.stop: str | None = None
        self.error: str | None = None
        self.cancel_requested = False


class Driver:
    """Owns one ``opencode acp`` child for an agent's private home and directory."""

    def __init__(self, options: dict) -> None:
        if not isinstance(options, dict) or set(options) != _OPTION_KEYS:
            raise ValueError("opencode driver options must be exactly " + ", ".join(sorted(_OPTION_KEYS)))
        if options["provider"] != "opencode" or not isinstance(options["actor"], str) or not options["actor"].strip():
            raise ValueError("opencode driver requires provider 'opencode' and an actor")
        self._cwd = _directory(options, "cwd")
        home = _directory(options, "home")
        _directory(options, "state_dir")
        argv = options["argv"]
        validate(argv)
        env = options["env"]
        if not isinstance(env, dict) or any(
            not isinstance(key, str) or not _ENV_NAME.fullmatch(key) or not isinstance(value, str) or "\x00" in value
            for key, value in env.items()
        ):
            raise ValueError("opencode driver env must map non-empty names to strings")
        self._executable = _executable(argv[0], env)
        self._args = list(argv[1:])
        # OpenCode keeps its config, sessions and credentials under HOME; the
        # worker owns that home, so a private environment may only agree with it.
        if "HOME" in env and env["HOME"] != home:
            raise ValueError("opencode driver env HOME conflicts with the worker's home")
        self._env = dict(env, HOME=home)
        _approvals(self._env, self._cwd, _agent(argv))
        self._lock = threading.Condition()
        self._io = threading.Lock()
        self._proc = None
        self._reader = None
        self._born = 0
        self._session = None
        self._version = ""
        self._reset()

    def _reset(self) -> None:
        self._fault: Exception | None = None
        self._closing = False
        self._seq = 0
        self._responses: dict[int, dict] = {}
        self._pending: set[int] = set()
        self._task: _Task | None = None
        self._tools: dict[str, str] = {}
        self._dialogs = 0
        self._last_stop: str | None = None
        self._expected: str | None = None
        self._entries: dict = {}
        self._revision: str | None = None
        self._replaying = False
        self._dirty = False
        self._changes = 0
        self._stage = ""

    # -- lifecycle

    def open(self, checkpoint: dict | None = None) -> None:
        """Launch OpenCode and wait until it reports the checkpointed session,
        or a fresh one only when ``checkpoint`` is ``None``."""
        with self._lock:
            if self._proc is not None:
                raise RuntimeError("opencode_residency_already_open")
        resume = None if checkpoint is None else _checkpoint(checkpoint)
        if resume is not None and resume.get("opencode_work_dir") not in (None, os.path.realpath(self._cwd)):
            raise ValueError("opencode_residency_work_dir_mismatch")
        argv = [self._executable, *self._args, "acp", "--cwd", self._cwd]
        try:
            proc = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                    cwd=self._cwd, env=self._env, start_new_session=True)
        except OSError as exc:
            raise RuntimeError("opencode_residency_start_failed") from exc
        with self._lock:
            self._reset()
            try:
                self._born = _start_time(proc.pid)
            except ProcessLookupError:
                pass  # already gone; the handshake reports the exit
            self._proc = proc
            self._expected = resume["session_id"] if resume else None
            self._reader = threading.Thread(target=self._read_stdout, args=(proc,), daemon=True)
            self._reader.start()
            threading.Thread(target=self._drain_stderr, args=(proc.stderr,), daemon=True).start()
        try:
            hello = self._request("initialize", _CLIENT, _START_BUDGET)
            capabilities, info = hello.get("agentCapabilities"), hello.get("agentInfo")
            if (type(hello.get("protocolVersion")) is not int or hello["protocolVersion"] != 1
                    or not isinstance(capabilities, dict) or not isinstance(info, dict)
                    or info.get("name") != "OpenCode" or not isinstance(info.get("version"), str)
                    or (resume is not None and capabilities.get("loadSession") is not True)):
                raise RuntimeError("opencode_residency_agent_unsupported")
            if resume is None:
                session = self._request("session/new", {"cwd": self._cwd, "mcpServers": []}, _REQUEST_TIMEOUT).get("sessionId")
                if not isinstance(session, str) or not _SESSION_ID.fullmatch(session):
                    raise RuntimeError("opencode_residency_protocol_invalid")
                with self._lock:
                    self._expected = session
            else:
                session = resume["session_id"]
                self._confirm(session)
                revision = self._replay(session)
                if resume["revision"] != revision:
                    raise RuntimeError("opencode_residency_revision_mismatch")
            self._confirm(session)
            with self._lock:
                self._session, self._version = session, info["version"]
        except BaseException:
            try:
                self.close()
            except Exception as close_error:
                self.destroy()
                raise RuntimeError("opencode_residency_open_failed_child_kept_running") from close_error
            raise

    def close(self) -> None:
        """Stop the child cooperatively and verify that it exited. A task in
        flight is refused, never aborted; a child that does not cooperate is
        left running and reported with ``TimeoutError``."""
        proc = self._proc
        if proc is None or proc.poll() is not None and (self._reader is None or not self._reader.is_alive()):
            with self._lock:
                self._proc = None
            return
        with self._lock:
            if self._task is not None:
                raise RuntimeError("opencode_residency_busy")
            self._closing = True
        with self._io:
            try:
                proc.stdin.close()
            except OSError:
                pass
        try:
            proc.wait(timeout=_CLOSE_BUDGET)
        except subprocess.TimeoutExpired:
            raise TimeoutError("opencode_residency_close_unconfirmed") from None
        self._reader.join(timeout=_CLOSE_BUDGET)
        with self._lock:
            if self._proc is proc:
                self._proc = None
            self._task = None
            self._fault = None  # the stream ended by the cooperative exit, not by a failure
            self._closing = False
            self._lock.notify_all()

    def destroy(self) -> None:
        """Emergency teardown for final project shutdown: signal only the
        process group this driver started, and only while the leader's identity
        is intact. OpenCode runs tool commands in child processes, so the whole
        group must go or they would be orphaned."""
        proc = self._proc
        if proc is None:
            return
        if proc.poll() is None:
            if not self._born or _start_time(proc.pid) != self._born:
                raise ProcessLookupError("opencode_residency_child_identity_changed")
            for number in (signal.SIGTERM, signal.SIGKILL):
                try:
                    os.killpg(proc.pid, number)
                except ProcessLookupError:
                    break
                try:
                    proc.wait(timeout=_CLOSE_BUDGET)
                    break
                except subprocess.TimeoutExpired:
                    continue
        self._reader.join(timeout=_CLOSE_BUDGET)
        with self._lock:
            if self._proc is proc:
                self._proc = None

    # -- native state

    def probe(self) -> dict:
        """Native session identity, replayed history revision and strict idleness."""
        proc = self._require()
        with self._lock:
            refresh = self._dirty and self._task is None
        if refresh:
            self._replay(self._session)
        with self._lock:
            if self._fault is not None:
                raise self._fault
            blocking = [reason for reason, busy in (
                ("task_running", self._task is not None),
                ("approval_pending", self._dialogs > 0),
                ("tool_pending", any(status not in _SETTLED for status in self._tools.values())),
            ) if busy]
            if blocking:
                reason = blocking[0]
            else:
                reason = "fresh" if not self._entries and self._last_stop is None else "idle" if self._last_stop in (None, "end_turn") else "idle_" + self._last_stop
            if self._revision is None:
                self._revision = _digest(self._entries)
            return {"session_id": self._session, "revision": self._revision, "idle": not blocking,
                    "reason": reason, "pid": proc.pid}

    def checkpoint(self) -> dict:
        """Extra native fields the supervisor merges with session_id and revision."""
        probe = self.probe()
        if not probe["idle"]:
            raise RuntimeError(f"opencode_residency_not_idle: {probe['reason']}")
        return {"opencode_agent_version": self._version, "opencode_work_dir": os.path.realpath(self._cwd)}

    def waiting(self) -> str:
        """Bounded diagnostic for a task that does not return: the wait stage
        and what OpenCode showed meanwhile. Codes only, never payloads."""
        with self._lock:
            task = self._task
            if task is None:
                return "opencode_residency_wait_" + self._stage if self._stage else ""
            flags = "".join(letter for letter, seen in (
                ("e", task.echo), ("t", bool(task.texts)),
                ("o", any(status not in _SETTLED for status in self._tools.values())), ("a", self._dialogs > 0)) if seen)
            seconds = min(99999, int(time.monotonic() - task.sent_at)) if task.sent_at else 0
            return f"opencode_residency_wait_{'cancel' if task.cancel_requested else 'prompt'}:{flags}:{seconds}"

    def _matching(self, body: str) -> int:
        """User messages of the last replay whose joined chunks equal ``body``."""
        return sum(1 for entry in self._entries.values() if entry[0] == "user" and entry[2] == body)

    # -- tasks

    def run(self, body: str, *, delivery_id: str, reply: bool) -> str:
        """Send one prompt and return the final assistant text once OpenCode
        reported the session idle. ``reply`` records whether the caller needs
        that text; it never shortens the wait."""
        if (not isinstance(body, str) or not body.strip() or not isinstance(delivery_id, str) or not delivery_id
                or type(reply) is not bool):
            raise ValueError("opencode run needs a body, a delivery id and a boolean reply")
        proc = self._require()
        with self._lock:
            # OpenCode queues a second prompt on a busy session and cancels it
            # with the first, so an earlier task must settle before this one.
            self._stage = "previous_task"
            self._wait(lambda: self._task is None, None, None)
            if self._closing:
                self._stage = ""
                raise RuntimeError("opencode_residency_closing")
            self._seq += 1
            self._pending.add(self._seq)
            task = self._task = _Task(body, self._seq, self._matching(body))
            self._stage = "confirm"
        try:
            self._confirm(self._session)
            with self._lock:
                self._stage, task.sent_at = "prompt", time.monotonic()
            self._send({"jsonrpc": "2.0", "id": task.request_id, "method": "session/prompt",
                        "params": {"sessionId": self._session, "prompt": [{"type": "text", "text": body}]}})
        except BaseException:
            with self._lock:
                self._pending.discard(task.request_id)
                self._stage = ""
                if self._task is task:
                    self._task = None
                    self._lock.notify_all()
            raise
        with self._lock:
            self._wait(lambda: task.settled, None, None)
            self._stage = ""
        if task.error is not None:
            raise RuntimeError(task.error)
        if task.stop != "end_turn":
            raise RuntimeError("opencode_residency_task_" + task.stop)
        # OpenCode 1.19 does not echo a prompt on the live stream. The native
        # confirmation is the exact body stored as one user message of the
        # exact session, read back with one replay once the session is idle.
        self._replay(self._session)
        with self._lock:
            confirmed = self._matching(body) > task.before
        if not confirmed:
            raise RuntimeError("opencode_residency_prompt_unconfirmed")
        return next((text for text in reversed(list(task.texts.values())) if text), "")

    def cancel(self) -> None:
        """Abort the current task only; a late cancel never reaches the next one."""
        self._require()
        with self._lock:
            task = self._task
            if task is None or task.cancel_requested or task.settled:
                return
            task.cancel_requested = True
            session = self._session
        self._send({"jsonrpc": "2.0", "method": "session/cancel", "params": {"sessionId": session}})
        with self._lock:
            self._wait(lambda: self._task is not task, _CANCEL_BUDGET, "opencode_residency_cancel_unconfirmed")

    # -- internals

    def _require(self) -> subprocess.Popen:
        with self._lock:
            if self._fault is not None:
                raise self._fault
            if self._proc is None or self._proc.poll() is not None:
                raise ProcessLookupError("opencode_residency_not_running")
            return self._proc

    def _wait(self, done, timeout: float | None, message: str | None) -> None:
        end = None if timeout is None else time.monotonic() + timeout
        while not done():
            if self._fault is not None:
                raise self._fault
            if end is not None and time.monotonic() >= end:
                if message is None:
                    return
                raise TimeoutError(message)
            self._lock.wait(0.1)

    def _request(self, method: str, params: dict, timeout: float) -> dict:
        proc = self._require()
        with self._lock:
            self._seq += 1
            request_id = self._seq
            self._pending.add(request_id)
        self._send({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params})
        with self._lock:
            self._wait(lambda: request_id in self._responses, timeout, None)
            self._pending.discard(request_id)
            response = self._responses.pop(request_id, None)
            if response is None:
                if self._fault is not None:
                    raise self._fault
                if proc.poll() is not None:
                    raise RuntimeError("opencode_residency_child_exited")
                raise TimeoutError(f"opencode_residency_{method.replace('/', '_')}_timeout")
        if "error" in response:
            raise RuntimeError(f"opencode_residency_{method.replace('/', '_')}_rejected")
        if not isinstance(response.get("result"), dict):
            raise RuntimeError("opencode_residency_protocol_invalid")
        return response["result"]

    def _confirm(self, session: str) -> None:
        sessions = self._request("session/list", {}, _REQUEST_TIMEOUT).get("sessions")
        if not isinstance(sessions, list):
            raise RuntimeError("opencode_residency_protocol_invalid")
        matches = [entry for entry in sessions if isinstance(entry, dict) and entry.get("sessionId") == session]
        if len(matches) != 1:
            raise RuntimeError("opencode_residency_session_unavailable")
        if os.path.realpath(str(matches[0].get("cwd"))) != os.path.realpath(self._cwd):
            raise RuntimeError("opencode_residency_work_dir_mismatch")

    def _replay(self, session: str) -> str:
        """Replay the session the way a wake will see it and digest that history."""
        with self._lock:
            changes = self._changes
            self._replaying, self._entries, self._revision = True, {}, None
        try:
            self._request("session/load", {"sessionId": session, "cwd": self._cwd, "mcpServers": []}, _REQUEST_TIMEOUT)
        finally:
            with self._lock:
                self._replaying = False
                if self._changes == changes:
                    self._dirty = False
        with self._lock:
            if self._revision is None:
                self._revision = _digest(self._entries)
            return self._revision

    def _send(self, message: dict) -> None:
        try:
            stream = self._proc.stdin
            with self._io:
                stream.write((json.dumps(message) + "\n").encode("ascii"))
                stream.flush()
        except (OSError, ValueError, AttributeError):
            self._fail(RuntimeError("opencode_residency_child_exited"))
            raise self._fault

    def _fail(self, fault: Exception) -> Exception:
        with self._lock:
            if self._fault is None:
                self._fault = fault
            self._lock.notify_all()
            return self._fault

    def _read_stdout(self, proc: subprocess.Popen) -> None:
        try:
            while True:
                raw = proc.stdout.readline(_LINE_LIMIT + 1)
                if not raw:
                    raise RuntimeError("opencode_residency_child_exited")
                if len(raw) > _LINE_LIMIT or not raw.endswith(b"\n"):
                    raise RuntimeError("opencode_residency_protocol_invalid")
                try:
                    message = json.loads(raw, parse_constant=_reject_constant)
                except ValueError:
                    message = None
                if not isinstance(message, dict):
                    raise RuntimeError("opencode_residency_protocol_invalid")
                if "method" in message:
                    if "id" in message:
                        self._refuse(message)
                    else:
                        with self._lock:
                            self._update(message.get("params"))
                else:
                    self._response(message)
        except Exception as exc:
            self._fail(exc if isinstance(exc, RuntimeError) else RuntimeError("opencode_residency_protocol_invalid"))

    def _response(self, message: dict) -> None:
        with self._lock:
            if type(message.get("id")) is int and message["id"] in self._pending:
                self._responses[message["id"]] = message
                task = self._task
                if task is not None and task.request_id == message["id"]:
                    self._settle(task, message)
                self._lock.notify_all()

    def _settle(self, task: _Task, message: dict) -> None:
        result = message.get("result")
        stop = result.get("stopReason") if isinstance(result, dict) else None
        if "error" in message:
            task.error = "opencode_residency_session_prompt_rejected"
        elif not isinstance(stop, str):
            task.error = "opencode_residency_protocol_invalid"
        else:
            task.stop = self._last_stop = stop
        task.settled = True
        self._pending.discard(task.request_id)
        self._task = None

    def _refuse(self, request: dict) -> None:
        """Answer an interactive request without approving anything. A worker
        has nobody to ask, so a permission is cancelled (a native rejection)
        and anything else is an unsupported method; neither is left pending."""
        with self._lock:
            self._dialogs += 1
        refused = ({"jsonrpc": "2.0", "id": request["id"], "result": {"outcome": {"outcome": "cancelled"}}}
                   if request.get("method") == "session/request_permission" else
                   {"jsonrpc": "2.0", "id": request["id"], "error": {"code": -32601, "message": "opencode residency client has no interactive support"}})
        try:
            self._send(refused)
        finally:
            with self._lock:
                self._dialogs -= 1

    def _update(self, params: object) -> None:
        update = params.get("update") if isinstance(params, dict) else None
        if not isinstance(update, dict):
            raise RuntimeError("opencode_residency_protocol_invalid")
        if self._expected is not None and params.get("sessionId") != self._expected:
            raise RuntimeError("opencode_residency_session_mismatch")
        kind = update.get("sessionUpdate")
        if self._replaying:
            self._revision = None
            self._replayed(update, kind)
            return
        self._changes += 1
        self._dirty = True
        task = self._task
        if kind == "user_message_chunk":
            if task is not None:
                task.echo = True
        elif kind == "agent_message_chunk":
            message_id = update.get("messageId")
            if task is not None and isinstance(message_id, str):
                task.texts[message_id] = task.texts.get(message_id, "") + _text(update.get("content"))
        elif kind in ("tool_call", "tool_call_update"):
            if isinstance(update.get("toolCallId"), str) and isinstance(update.get("status"), str):
                self._tools[update["toolCallId"]] = update["status"]
        self._lock.notify_all()

    def _replayed(self, update: dict, kind: object) -> None:
        if kind in ("user_message_chunk", "agent_message_chunk"):
            key = ("user" if kind == "user_message_chunk" else "agent", update.get("messageId"))
            text = _text(update.get("content"))
            if key not in self._entries:
                self._entries[key] = [key[0], key[1], ""]
            self._entries[key][2] += text or json.dumps(update.get("content"), sort_keys=True)
        elif kind in ("tool_call", "tool_call_update"):
            key = ("tool", update.get("toolCallId"))
            if key not in self._entries:
                self._entries[key] = ["tool", key[1], None, None, None, None, None]
            for slot, field in ((2, "title"), (3, "kind"), (4, "status"), (5, "rawInput"), (6, "rawOutput")):
                if update.get(field) is not None:
                    self._entries[key][slot] = update[field]

    @staticmethod
    def _drain_stderr(stream) -> None:
        # OpenCode prints logs and diagnostics to stderr. Drain it so the
        # child never blocks; payloads are never kept or logged.
        try:
            while stream.read(65536):
                pass
        except OSError:
            pass


__all__ = ["Driver", "validate"]
