"""Claude Code residency driver over the native SDK stdio protocol.

The driver owns one ``claude -p --input-format stream-json --output-format
stream-json --replay-user-messages`` child and proves the native session before
anything else reaches its stdin:

* fresh (``checkpoint is None``): ``--session-id <uuid4>`` whose transcript does
  not exist yet;
* restored: ``--resume <uuid>`` only after the private transcript
  ``<config dir>/projects/<cwd key>/<uuid>.jsonl`` parses, belongs to that uuid
  and digests to the checkpoint revision.  Claude Code checks the resume target
  before it answers a control request: a missing, empty or malformed transcript
  prints ``result`` with ``startup_failure_reason: resume_target_not_found`` and
  exits, so its ``initialize`` success is positive evidence that this exact
  history was loaded.  The digest is computed again afterwards.

The digest covers every chain-linked transcript record (one carrying a
``uuid``): the conversation, its attachments and compaction boundaries.  Claude
Code appends unlinked markers (``queue-operation``, ``api-request*``,
``cost-state``, ``last-prompt``, ``mode``, ``atis-latch``) at start and around
turns; they are skipped so the digest is stable across restarts.
"""
from __future__ import annotations

from collections import deque
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import threading
import time
import uuid

PROVIDER = "claude"
TRANSPORT = ("-p", "--input-format", "stream-json", "--output-format", "stream-json", "--verbose",
             "--replay-user-messages")
_OPTION_KEYS = frozenset({"provider", "actor", "cwd", "home", "state_dir", "argv", "env"})
_CHECKPOINT_KEYS = frozenset({"session_id", "session_path", "revision", "leaf_id"})
_SESSION_ID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_LIFECYCLE_MARKERS = frozenset({"api-request-route", "api-request-shape", "api-request-blob", "api-request",
                                "queue-operation", "atis-latch", "cost-state", "last-prompt", "mode",
                                "file-history-snapshot", "summary"})
_FLAG, _VALUE, _VARIADIC, _OPTIONAL, _REFUSED = "flag", "value", "variadic", "optional", "refused"
# Options of the Claude Code 2.1 print-mode CLI.  Everything the driver owns
# (transport, session identity, persistence), every unattended-incompatible
# mode and every unknown option is refused.  Operator permission settings pass
# through unchanged; the driver never adds one.
_OPTIONS: dict[str, str] = {}


def _register(kind: str, *names: str) -> None:
    for name in names:
        _OPTIONS[name] = kind


_register(_REFUSED, "-p", "--print", "--input-format", "--output-format", "--replay-user-messages", "--verbose",
          "-c", "--continue", "-r", "--resume", "--session-id", "--fork-session", "--from-pr", "--teleport",
          "--cloud", "--environment", "--desktop", "--bg", "--background", "--remote-control",
          "--remote-control-session-name-prefix", "-w", "--worktree", "--tmux", "--no-session-persistence",
          "--bare", "--safe-mode", "--restricted", "--chrome", "--ide", "-h", "--help", "-v", "--version")
_register(_VALUE, "--agent", "--agents", "--append-system-prompt", "--autocompact", "--debug-file", "--effort",
          "--fallback-model", "--json-schema", "--max-budget-usd", "--model", "-n", "--name", "--permission-mode",
          "--permission-prompts", "--permission-prompt-tool", "--plugin-dir", "--plugin-url", "--setting-sources",
          "--settings", "--system-prompt", "--system-prompt-snapshot")
_register(_VARIADIC, "--add-dir", "--allowedTools", "--allowed-tools", "--betas", "--disallowedTools",
          "--disallowed-tools", "--file", "--mcp-config", "--tools")
_register(_OPTIONAL, "-d", "--debug", "--prompt-suggestions")
_register(_FLAG, "--allow-dangerously-skip-permissions", "--ax-screen-reader", "--brief",
          "--dangerously-skip-permissions", "--disable-slash-commands",
          "--exclude-dynamic-system-prompt-sections", "--forward-subagent-text", "--include-hook-events",
          "--include-partial-messages", "--no-chrome", "--strict-mcp-config")
_START_BUDGET = 30.0
_SETTLE = 1.0
_CANCEL_BUDGET = 5.0
_INTERRUPT_GRACE = 5.0
_CLOSE_BUDGET = 15.0
_TERM_BUDGET = 5.0
_EMPTY_REVISION = hashlib.sha256(b"").hexdigest()
_DENIAL = "CCB residency worker runs unattended: tool permission requests are denied."


class ClaudeTaskError(RuntimeError):
    """A native task ended without completing."""

    def __init__(self, reason: str, detail: str = "") -> None:
        super().__init__(reason)
        self.reason = reason
        self.detail = detail


class ClaudeProtocolError(RuntimeError):
    """The child deviated from the protocol this driver was verified against."""


def validate(argv) -> None:
    """Raise ``ValueError`` unless ``argv`` is an executable plus startup options
    the resident transport can carry unchanged."""
    if (not isinstance(argv, (list, tuple)) or not argv
            or any(not isinstance(part, str) or not part or "\x00" in part for part in argv)):
        raise ValueError("claude argv must be a non-empty list of strings")
    parts = list(argv)
    if parts[0].startswith("-"):
        raise ValueError("claude argv must start with the executable")
    index, flagged = 1, False
    while index < len(parts):
        token = parts[index]
        if not token.startswith("-"):
            # Only an interpreter's script may precede the options; a bare word
            # later is the positional prompt.
            if flagged or not os.path.isfile(token):
                raise ValueError("claude argv must not carry a prompt or subcommand")
            index += 1
            continue
        name, _, inline = token.partition("=")
        kind = _OPTIONS.get(name)
        if kind is None:
            raise ValueError(f"claude option is unknown: {name}")
        if kind is _REFUSED:
            raise ValueError(f"claude option is refused: {name}")
        flagged = True
        index += 1
        if inline:
            if kind is _FLAG:
                raise ValueError(f"claude option takes no value: {name}")
            continue
        value = parts[index] if index < len(parts) and not parts[index].startswith("-") else None
        if kind is _VALUE and value is None:
            raise ValueError(f"claude option needs a value: {name}")
        if value is not None:
            index += 1
            if kind is _VARIADIC:
                while index < len(parts) and not parts[index].startswith("-"):
                    index += 1


def _executable(name: str, env: dict[str, str]) -> str:
    path = name if os.sep in name else shutil.which(name, path=env.get("PATH") or os.defpath)
    if not path or not os.path.isfile(path) or not os.access(path, os.X_OK):
        raise ValueError("claude executable was not found or is not executable")
    return path


def _directory(options: dict, key: str) -> str:
    value = options[key]
    if not isinstance(value, str) or not os.path.isabs(value) or not os.path.isdir(value):
        raise ValueError(f"claude driver {key} must be an absolute directory")
    return value


def _within(path: str, root: str) -> bool:
    path, root = os.path.realpath(path), os.path.realpath(root)
    return os.path.commonpath([path, root]) == root


def _proc_stat(pid: int) -> list[str]:
    try:
        return Path(f"/proc/{int(pid)}/stat").read_text().rsplit(")", 1)[1].split()
    except FileNotFoundError:
        return ["X"]


def _start_time(pid: int) -> int:
    stat = _proc_stat(pid)
    if stat[0] in ("Z", "X"):
        raise ProcessLookupError
    return int(stat[19])


def _exit_code(proc) -> str:
    """The child's exit status without reaping it, so its group stays ours."""
    try:
        info = os.waitid(os.P_PID, proc.pid, os.WEXITED | os.WNOWAIT | os.WNOHANG)
        return f"code={os.waitstatus_to_exitcode(info.si_status)}" if info is not None else "pending"
    except (OSError, ValueError):
        return "unknown"


def _background_count(message: dict) -> int:
    """Tasks a ``background_tasks_changed`` notice reports as running."""
    counts = [len(value) for key, value in message.items() if isinstance(value, list) and "task" in key]
    counts += [value for key, value in message.items()
               if "count" in key and isinstance(value, int) and not isinstance(value, bool)]
    return max(counts, default=0)


def _text_of(message: dict) -> str:
    content = message.get("content")
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    return "".join(str(block.get("text") or "") for block in content
                   if isinstance(block, dict) and block.get("type") == "text")


class _History:
    """Incremental digest of the chain-linked records of one transcript."""

    def __init__(self, path: str, session_id: str) -> None:
        self.path, self.session_id = path, session_id
        self.lock = threading.Lock()
        self.revision = _EMPTY_REVISION
        self.leaf = ""
        self.records = 0
        self.writing = False
        self._digest = hashlib.sha256()
        self._offset = 0
        self._stamp = None

    def refresh(self) -> _History:
        """Fold in appended records; a corrupt transcript is a protocol fault."""
        with self.lock:
            try:
                info = os.stat(self.path)
            except FileNotFoundError:
                return self
            stamp = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)
            if stamp == self._stamp:
                return self
            if info.st_size < self._offset or (self._stamp is not None and stamp[:2] != self._stamp[:2]):
                self._digest, self._offset, self.records = hashlib.sha256(), 0, 0
            with open(self.path, "rb") as stream:
                stream.seek(self._offset)
                data = stream.read()
            cut = data.rfind(b"\n")
            self.writing = cut != len(data) - 1
            for raw in data[:cut + 1].splitlines():
                if raw.strip():
                    self._fold(raw)
            self._offset += cut + 1
            self._stamp = stamp
            return self

    def _fold(self, raw: bytes) -> None:
        try:
            record = json.loads(raw)
        except ValueError:
            raise ClaudeProtocolError("claude_transcript_malformed") from None
        if not isinstance(record, dict):
            raise ClaudeProtocolError("claude_transcript_malformed")
        if record.get("type") in _LIFECYCLE_MARKERS or "uuid" not in record:
            return
        if record.get("sessionId") not in (None, self.session_id):
            raise ClaudeProtocolError("claude_transcript_foreign_record")
        self._digest.update(json.dumps(record, sort_keys=True, separators=(",", ":")).encode() + b"\n")
        self.revision = self._digest.hexdigest()
        self.leaf = str(record["uuid"])
        self.records += 1


class _Task:
    def __init__(self, delivery_id: str, body: str) -> None:
        self.delivery_id, self.body = delivery_id, body
        self.uuid = str(uuid.uuid4())
        self.texts: list[str] = []
        self.sent = False
        self.cancel_requested = False
        self.interrupt_sent = False
        self.settled = None  # (outcome, detail) once the native turn ended


class Driver:
    """Owns one Claude Code SDK-stdio child for an agent's private home."""

    def __init__(self, options: dict) -> None:
        if os.name != "posix":
            raise ValueError("claude driver requires a POSIX host")
        if not isinstance(options, dict) or set(options) != _OPTION_KEYS:
            raise ValueError("claude driver options must be exactly " + ", ".join(sorted(_OPTION_KEYS)))
        if options["provider"] != PROVIDER or not isinstance(options["actor"], str) or not options["actor"].strip():
            raise ValueError("claude driver requires provider 'claude' and an actor")
        self._cwd = _directory(options, "cwd")
        home = _directory(options, "home")
        state = options["state_dir"]
        if not isinstance(state, str) or not os.path.isabs(state):
            raise ValueError("claude driver state_dir must be absolute")
        validate(options["argv"])
        env = options["env"]
        if not isinstance(env, dict) or any(
            not isinstance(key, str) or not key or "\x00" in key or not isinstance(value, str) or "\x00" in value
            for key, value in env.items()
        ):
            raise ValueError("claude driver env must map non-empty names to strings")
        self._executable = _executable(options["argv"][0], env)
        self._args = list(options["argv"][1:])
        # Claude Code reads its transcripts, state file and messaging sockets
        # from these; the worker owns them, so a private environment may only
        # agree with it.
        owned = {"HOME": home, "TMPDIR": os.path.join(state, "tmp")}
        if "HOME" in env and env["HOME"] != home:
            raise ValueError("claude driver env HOME conflicts with the worker's home")
        if "TMPDIR" in env and not (_within(env["TMPDIR"], home) or _within(env["TMPDIR"], state)):
            raise ValueError("claude driver env TMPDIR is outside the worker's directories")
        config = env.get("CLAUDE_CONFIG_DIR") or os.path.join(home, ".claude")
        if not os.path.isabs(config) or not _within(config, home):
            raise ValueError("claude driver CLAUDE_CONFIG_DIR must be inside the worker's home")
        if "TMPDIR" not in env:
            os.makedirs(owned["TMPDIR"], mode=0o700, exist_ok=True)
        self._env = dict(env, **owned)
        self._config_dir = config
        self._key = re.sub(r"[^A-Za-z0-9]", "-", os.path.realpath(self._cwd))
        self._lock = threading.Condition()
        self._io = threading.RLock()
        self._proc = None
        self._reader = None
        self._born = 0
        self._closing = False
        self._reset()

    def _reset(self) -> None:
        self._closing = False
        self._session_id = ""
        self._session_path = ""
        self._history = None
        self._ready = False
        self._fault: Exception | None = None
        self._task: _Task | None = None
        self._requests: dict[str, dict] = {}
        self._late: deque[str] = deque(maxlen=8)
        self._pending_controls = 0
        self._background = 0
        self._last_event = 0.0

    # -- lifecycle ---------------------------------------------------------

    def open(self, checkpoint: dict | None = None) -> None:
        """Launch Claude Code and wait until the checkpointed session is proven
        restored, or a fresh one is bound only when ``checkpoint`` is ``None``."""
        with self._lock:
            if self._proc is not None:
                raise RuntimeError("claude driver is already open")
        resume = self._resume_target(checkpoint)
        if resume:
            session_id, history = resume
            extra = ["--resume", session_id]
        else:
            history = None
            session_id = self._fresh()
            extra = ["--session-id", session_id]
        expected = history.revision if history else _EMPTY_REVISION
        argv = [self._executable, *self._args, *TRANSPORT, *extra]
        try:
            proc = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                    cwd=self._cwd, env=self._env, start_new_session=True)
        except OSError as exc:
            raise RuntimeError("claude could not be started") from exc
        with self._lock:
            self._reset()
            self._proc = proc
            self._born = _start_time(proc.pid)
            self._session_id = session_id
            self._session_path = self._session_file(session_id)
            self._history = history or _History(self._session_path, session_id)
            self._reader = threading.Thread(target=self._read_stdout, args=(proc,), daemon=True)
            self._reader.start()
            threading.Thread(target=self._drain_stderr, args=(proc.stderr,), daemon=True).start()
        try:
            response = self._request(_START_BUDGET, {"subtype": "initialize"})
            data = response.get("response")
            if (response.get("subtype") != "success" or not isinstance(data, dict)
                    or not isinstance(data.get("pid"), int) or not isinstance(data.get("claude_code_version"), str)
                    or data.get("session_state") != "idle" or response.get("pending_permission_requests") != []
                    or response.get("pending_user_dialog_requests") != []):
                raise ClaudeProtocolError("claude did not confirm an idle sdk session")
            with self._lock:
                # Anything the resume reports instead of waiting arrives here.
                self._lock.wait_for(lambda: self._fault is not None, _SETTLE)
                if self._fault:
                    raise self._fault
            if self._history.refresh().revision != expected:
                raise ValueError("claude_revision_changed")
            with self._lock:
                self._ready = True
                self._last_event = time.monotonic()
        except BaseException as exc:
            try:
                self.close()
            except Exception as close_error:
                raise RuntimeError("claude child kept running after a failed open") from close_error
            raise exc

    def close(self) -> None:
        """Stop an idle child cooperatively (stdin EOF) and verify that it
        exited.  A busy worker is refused and a child that ignores the EOF is
        left running and reported with ``TimeoutError``; hibernation never
        aborts a task or force-kills."""
        proc = self._proc
        if proc is None:
            return
        with self._lock:
            if self._task is not None:
                raise RuntimeError("claude worker is busy")
            self._closing = True
        with self._io:
            try:
                proc.stdin.close()
            except OSError:
                pass
        try:
            proc.wait(timeout=_CLOSE_BUDGET)
        except subprocess.TimeoutExpired:
            raise TimeoutError("claude child ignored stdin EOF") from None
        self._reader.join(timeout=_CLOSE_BUDGET)
        with self._lock:
            if self._proc is proc:
                self._proc = None

    def destroy(self) -> None:
        """Emergency teardown for aborts and final shutdown: signal only the
        process group this driver's child leads, and only while the unreaped
        child keeps that identity ours.  ``close`` never comes through here."""
        proc = self._proc
        if proc is None:
            return
        if proc.returncode is None:
            self._signal_group(proc, signal.SIGTERM)
            deadline = time.monotonic() + _TERM_BUDGET
            while time.monotonic() < deadline and _proc_stat(proc.pid)[0] not in ("Z", "X"):
                time.sleep(0.02)
            # A tool may ignore TERM and outlive its leader.  The leader is
            # still unreaped, so the group is still ours.
            self._signal_group(proc, signal.SIGKILL)
            proc.wait(timeout=_CLOSE_BUDGET)
        self._reader.join(timeout=_CLOSE_BUDGET)
        with self._lock:
            if self._proc is proc:
                self._proc = None

    def _signal_group(self, proc, sig) -> None:
        """Signal the group led by child ``proc`` while it is provably ours: an
        unreaped child (alive with its recorded start time, or a zombie) whose
        id is also its group id."""
        stat = _proc_stat(proc.pid)
        if (proc.returncode is not None or stat[0] == "X"
                or (stat[0] != "Z" and int(stat[19]) != self._born)
                or os.getpgid(proc.pid) != proc.pid):
            raise ProcessLookupError("claude child identity changed")
        try:
            os.killpg(proc.pid, sig)
        except ProcessLookupError:
            pass  # The group is already empty.

    def _session_file(self, session_id: str) -> str:
        return os.path.join(self._config_dir, "projects", self._key, f"{session_id}.jsonl")

    def _fresh(self) -> str:
        for _ in range(8):
            session_id = str(uuid.uuid4())
            if not os.path.lexists(self._session_file(session_id)):
                return session_id
        raise RuntimeError("claude fresh session ids collide")

    def _resume_target(self, checkpoint: dict | None) -> tuple[str, _History] | None:
        if checkpoint is None:
            return None
        if not isinstance(checkpoint, dict) or not {"session_id", "revision"} <= set(checkpoint) <= _CHECKPOINT_KEYS:
            raise ValueError("claude checkpoint must hold session_id and revision")
        session_id, revision = checkpoint.get("session_id"), checkpoint.get("revision")
        if not isinstance(session_id, str) or not _SESSION_ID.fullmatch(session_id):
            raise ValueError("claude checkpoint session_id is not a session uuid")
        if not isinstance(revision, str) or not revision:
            raise ValueError("claude checkpoint revision is invalid")
        path = self._session_file(session_id)
        recorded = checkpoint.get("session_path")
        if recorded is not None and recorded != path:
            raise ValueError("claude checkpoint session_path is outside the worker's transcript dir")
        if os.path.islink(path) or not os.path.isfile(path):
            raise ValueError("claude_transcript_missing")
        history = _History(path, session_id).refresh()
        if history.records == 0:
            raise ValueError("claude_transcript_empty")
        if history.revision != revision:
            raise ValueError("claude_revision_mismatch")
        leaf = checkpoint.get("leaf_id")
        if leaf is not None and leaf != history.leaf:
            raise ValueError("claude_leaf_mismatch")
        return session_id, history

    # -- observation -------------------------------------------------------

    def probe(self) -> dict:
        """Native session identity, transcript revision and strict idleness."""
        proc = self._proc
        if proc is None:
            raise RuntimeError("claude driver is closed")
        history = self._history.refresh()
        with self._lock:
            reasons = ["starting" if not self._ready else "", "task_in_flight" if self._task else "",
                       "control_pending" if self._pending_controls else "",
                       "background_pending" if self._background else "",
                       "recent_activity" if time.monotonic() - self._last_event < _SETTLE else ""]
            if self._fault:
                reasons.insert(0, f"fault:{self._fault}")
        if history.writing:
            reasons.append("transcript_writing")
        reasons = [reason for reason in reasons if reason]
        return {"session_id": self._session_id, "revision": history.revision, "idle": not reasons,
                "reason": reasons[0] if reasons else "idle", "pid": proc.pid,
                "session_path": self._session_path, "leaf_id": history.leaf}

    def checkpoint(self) -> dict:
        """Extra native fields the supervisor merges with session_id and revision."""
        probe = self.probe()
        if self._history.records == 0:
            raise ValueError("claude_history_not_durable")
        if not probe["idle"]:
            raise RuntimeError(f"claude worker is not idle: {probe['reason']}")
        return {"session_path": probe["session_path"], "leaf_id": probe["leaf_id"], "revision": probe["revision"]}

    # -- tasks -------------------------------------------------------------

    def run(self, body: str, *, delivery_id: str, reply: bool) -> str:
        """Send one message and return its final assistant text once the native
        turn completed, whatever ``reply`` says: a task is never reported done
        on acceptance alone."""
        if (not isinstance(body, str) or not body.strip() or not isinstance(delivery_id, str) or not delivery_id
                or not isinstance(reply, bool)):
            raise ValueError("claude run needs a body, a delivery id and a boolean reply")
        proc = self._proc
        if proc is None:
            raise RuntimeError("claude driver is closed")
        task = _Task(delivery_id, body)
        with self._lock:
            self._check()
            # One native turn is in flight at a time.
            self._wait(lambda: self._task is None, None, "claude task did not finish")
            self._task = task
        with self._io:
            with self._lock:
                if task.cancel_requested:
                    self._settle(task, "cancelled", "")
                task.sent = True
            if task.settled is None:
                try:
                    self._write(proc, {"type": "user", "uuid": task.uuid, "parent_tool_use_id": None,
                                       "session_id": self._session_id,
                                       "message": {"role": "user", "content": [{"type": "text", "text": body}]}})
                except OSError:
                    with self._lock:
                        self._fail(ClaudeProtocolError("claude stdin closed"))
                with self._lock:
                    aborted = task.cancel_requested
            else:
                aborted = False
        if aborted and task.settled is None:
            self._interrupt(proc, task)
        with self._lock:
            self._wait(lambda: task.settled is not None, None, "claude task did not finish")
            outcome, detail = task.settled
        if outcome != "complete":
            raise ClaudeTaskError(outcome, detail)
        return detail

    def cancel(self) -> None:
        """Abort the current task only; a late cancel never reaches the next one."""
        proc = self._proc
        if proc is None:
            raise RuntimeError("claude driver is closed")
        with self._lock:
            task = self._task
        if task is None:
            return
        with self._lock:
            task.cancel_requested = True
        self._interrupt(proc, task)

    def _interrupt(self, proc, task: _Task) -> None:
        """Abort ``task`` natively, then bound the wait for its turn to end."""
        request_id = uuid.uuid4().hex
        with self._io:
            with self._lock:
                if task.interrupt_sent or task.settled is not None:
                    return
                task.interrupt_sent = True
                self._requests[request_id] = holder = {}
            try:
                self._write(proc, {"type": "control_request", "request_id": request_id,
                                   "request": {"subtype": "interrupt"}})
            except OSError:
                with self._lock:
                    self._fail(ClaudeProtocolError("claude stdin closed"))
                return
        with self._lock:
            self._wait(lambda: "response" in holder or self._fault is not None, _CANCEL_BUDGET,
                       "claude interrupt was not acknowledged")
            if self._fault:
                raise self._fault
            if holder["response"].get("subtype") != "success":
                raise ClaudeProtocolError("claude interrupt was refused")
            # An acknowledged interrupt whose turn never reports is over.
            self._lock.wait_for(lambda: task.settled is not None, _INTERRUPT_GRACE)
            if task.settled is None:
                self._late.append(task.uuid)
                self._settle(task, "cancelled", "")

    # -- protocol ----------------------------------------------------------

    def _check(self) -> None:
        if self._fault:
            raise self._fault
        if not self._ready or self._closing:
            raise RuntimeError("claude driver is not ready")

    def _wait(self, predicate, timeout, message) -> None:
        if not self._lock.wait_for(predicate, timeout):
            raise RuntimeError(message)

    def _request(self, timeout: float, request: dict) -> dict:
        request_id = uuid.uuid4().hex
        with self._lock:
            self._requests[request_id] = holder = {}
        try:
            self._write(self._proc, {"type": "control_request", "request_id": request_id, "request": request})
        except OSError:
            with self._lock:
                # The resume verdict may already be on its way out.
                self._lock.wait_for(lambda: self._fault is not None, 1.0)
                raise self._fault or ClaudeProtocolError("claude stdin closed")
        with self._lock:
            self._wait(lambda: "response" in holder or self._fault is not None, timeout,
                       "claude control request timed out")
            if self._fault:
                raise self._fault
            return holder["response"]

    def _write(self, proc, message: dict) -> None:
        with self._io:
            proc.stdin.write(json.dumps(message).encode() + b"\n")
            proc.stdin.flush()

    def _fail(self, fault: Exception) -> None:
        with self._lock:
            if self._fault is None:
                self._fault = fault
            if self._task is not None:
                self._settle(self._task, "failed", str(self._fault))
            self._lock.notify_all()

    def _settle(self, task: _Task, outcome: str, detail: str) -> None:
        if task.settled is None:
            task.settled = (outcome, detail)
        if self._task is task:
            self._task = None
        self._lock.notify_all()

    def _read_stdout(self, proc) -> None:
        try:
            for raw in proc.stdout:
                try:
                    message = json.loads(raw)
                except ValueError:
                    message = None
                if not isinstance(message, dict):
                    self._fail(ClaudeProtocolError("claude_stdout_not_json"))
                    break
                replies = self._message(message)
                for reply in replies:
                    self._write(proc, reply)
                with self._lock:
                    self._pending_controls = 0
        except (OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
            self._fail(ClaudeProtocolError(f"claude_protocol_fault:{type(exc).__name__}"))
        finally:
            with self._lock:
                if not self._closing and self._fault is None:
                    self._fault = ClaudeProtocolError(f"claude_child_exited:{_exit_code(proc)}")
                if self._task is not None:
                    self._settle(self._task, "failed", str(self._fault))
                self._lock.notify_all()

    @staticmethod
    def _drain_stderr(stream) -> None:
        """Keep the pipe draining without keeping its content."""
        try:
            while stream.read(65536):
                pass
        except OSError:
            pass

    def _message(self, message: dict) -> list[dict]:
        """Fold one stdout message into the driver state; return control replies."""
        with self._lock:
            if self._fault:
                return []
            if message.get("type") != "control_response":
                self._last_event = time.monotonic()
            if message.get("session_id") not in (None, self._session_id):
                self._fail(ClaudeProtocolError("claude_session_mismatch"))
                return []
            kind = message.get("type")
            task = self._task
            if kind == "control_response":
                response = message.get("response")
                if not isinstance(response, dict) or not isinstance(response.get("request_id"), str):
                    self._fail(ClaudeProtocolError("claude_control_response_invalid"))
                    return []
                holder = self._requests.pop(response["request_id"], None)
                if holder is not None:
                    holder["response"] = response
                    self._lock.notify_all()
                return []
            if kind == "control_request":
                self._pending_controls = 1
                return [self._answer(message)]
            if kind == "result":
                self._result(message)
            elif kind == "system":
                if message.get("subtype") == "background_tasks_changed":
                    self._background = _background_count(message)
            elif kind == "assistant" and task is not None:
                text = _text_of(message.get("message") or {})
                if text:
                    task.texts.append(text)
            return []

    def _answer(self, message: dict) -> dict:
        """Answer a child-initiated control request without granting anything."""
        request, request_id = message.get("request"), message.get("request_id")
        if not isinstance(request, dict) or not isinstance(request_id, str):
            self._fail(ClaudeProtocolError("claude_control_request_invalid"))
            request, request_id = {}, request_id if isinstance(request_id, str) else ""
        subtype = request.get("subtype")
        if subtype == "can_use_tool":
            # Unattended: fail closed instead of leaving an approval pending.
            response = {"subtype": "success", "request_id": request_id,
                        "response": {"behavior": "deny", "message": _DENIAL}}
        elif subtype == "hook_callback":
            response = {"subtype": "success", "request_id": request_id, "response": {"output": {}}}
        else:
            response = {"subtype": "error", "request_id": request_id,
                        "error": "ccb residency worker does not support this control request"}
        return {"type": "control_response", "response": response}

    def _result(self, message: dict) -> None:
        if not self._ready:
            self._fail(ClaudeProtocolError(f"claude_startup_{message.get('startup_failure_reason') or 'result'}"))
            return
        echo = message.get("user_message_uuid")
        task = self._task
        if task is not None and (echo is None or echo == task.uuid
                                 or echo in (message.get("user_message_uuids") or ())):
            detail = message.get("result")
            if task.cancel_requested:
                self._settle(task, "cancelled", "")
            elif message.get("is_error") is True:
                self._settle(task, "error:" + str(message.get("terminal_reason") or message.get("api_error")
                                                 or message.get("subtype") or "turn"),
                             detail if isinstance(detail, str) else "")
            else:
                self._settle(task, "complete", detail if isinstance(detail, str) else "".join(task.texts))
        elif echo is not None and echo not in self._late:
            # A turn nobody sent through this driver: the session is shared.
            self._fail(ClaudeProtocolError("claude_result_for_unknown_message"))


__all__ = ["Driver", "ClaudeProtocolError", "ClaudeTaskError", "PROVIDER", "validate"]
