"""Shared Agent Client Protocol (ACP) stdio transport for resident workers.

Stdlib only. One ``Transport`` owns one dedicated child that speaks ACP over
stdio: JSON-RPC 2.0 with one object per line. A request carries an ``id`` its
response echoes, a notification carries none, and an agent may itself send
requests to the client. The transport starts the child in its own session,
performs ``initialize``, routes every response, streams notifications to the
adapter under ``lock`` and fails every waiter when the child exits or the
stream breaks.

The client approves nothing: ``session/request_permission`` is answered
``cancelled``, which agents treat as a rejection, and any other request is
answered with ``method not found``; nothing interactive is left pending. The
adapter never writes to the child's stdio itself.

``close`` is cooperative: it closes stdin and waits. A child that does not
exit is left running and reported with ``TimeoutError``, never signalled.
``destroy`` is the only path that signals, and only the process group of a
child whose pid and start time still match this transport's ``Popen``.
"""
from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import threading
import time

OPTION_KEYS = frozenset({"provider", "actor", "cwd", "home", "state_dir", "argv", "env"})
CLIENT = {"protocolVersion": 1, "clientCapabilities": {"fs": {"readTextFile": False, "writeTextFile": False}, "terminal": False}}
START_BUDGET = 60.0
CLOSE_BUDGET = 15.0
LINE_LIMIT = 64 * 1024 * 1024
_PERMISSION = "session/request_permission"
_CANCELLED = {"outcome": {"outcome": "cancelled"}}
_UNSUPPORTED = {"code": -32601, "message": "ccb residency client has no interactive support"}


class Refused(RuntimeError):
    """The agent answered a request with a JSON-RPC error; ``rpc`` is its code."""

    def __init__(self, reason: str, rpc: object) -> None:
        super().__init__(reason)
        self.rpc = rpc


def launch(options: dict, provider: str) -> tuple[str, dict[str, str]]:
    """Validate the common driver options; ``(cwd, environment)`` with ``HOME`` set to the private home."""
    if not isinstance(options, dict) or set(options) != OPTION_KEYS:
        raise ValueError(f"{provider} driver options must be exactly " + ", ".join(sorted(OPTION_KEYS)))
    if options["provider"] != provider or not isinstance(options["actor"], str) or not options["actor"].strip():
        raise ValueError(f"{provider} driver requires provider '{provider}' and an actor")
    cwd, home = directory(options, "cwd"), directory(options, "home")
    directory(options, "state_dir")
    env = options["env"]
    if not isinstance(env, dict) or any(
        not isinstance(key, str) or not key or "\x00" in key or not isinstance(value, str) or "\x00" in value
        for key, value in env.items()
    ):
        raise ValueError(f"{provider} driver env must map non-empty names to strings")
    # The worker owns the provider's home, so a private environment may only agree with it.
    if "HOME" in env and env["HOME"] != home:
        raise ValueError(f"{provider} driver env HOME conflicts with the worker's home")
    return cwd, dict(env, HOME=home)


def directory(options: dict, key: str) -> str:
    value = options[key]
    if not isinstance(value, str) or not value or "\x00" in value or not os.path.isabs(value):
        raise ValueError(f"driver option {key} must be an absolute path")
    if not os.path.isdir(value):
        raise ValueError(f"driver option {key} is not a directory")
    return value


def executable(name: str, env: dict[str, str]) -> str:
    """The executable file a launcher name resolves to under the private ``PATH``."""
    if "/" not in name:
        name = shutil.which(name, path=env.get("PATH") or os.defpath) or ""
    if not (os.path.isabs(name) and os.path.isfile(name) and os.access(name, os.X_OK)):
        raise ValueError("provider executable is not an executable file")
    return name


def _reject_constant(name: str) -> None:
    raise ValueError("message contains " + name)


def _start_time(pid: int) -> int:
    with open(f"/proc/{pid}/stat", "rb") as stream:
        fields = stream.read().rsplit(b")", 1)[1].split()
    if fields[0] in (b"Z", b"X"):
        raise ProcessLookupError
    return int(fields[19])


class Transport:
    """One ACP stdio child. ``on_notification(method, params)`` runs under ``lock``."""

    def __init__(self, provider: str, argv: list[str], *, cwd: str, env: dict[str, str], on_notification) -> None:
        self._code = lambda name: f"{provider}_residency_{name}"
        self._argv, self._cwd, self._env = list(argv), cwd, env
        self._on_notification = on_notification
        self.lock = threading.Condition()
        self._io = threading.Lock()
        self._proc = None
        self._reader = None
        self._born = 0
        self._fault: Exception | None = None
        self._closing = False
        self._seq = 0
        self._pending: set[int] = set()
        self._responses: dict[int, dict] = {}
        self.dialogs = 0  # agent requests whose answer is being written

    @property
    def pid(self) -> int:
        return self._proc.pid

    @property
    def live(self) -> bool:
        with self.lock:
            return self._proc is not None and self._fault is None and self._proc.poll() is None

    @property
    def closing(self) -> bool:
        return self._closing

    # -- lifecycle

    def start(self) -> dict:
        """Spawn the child and complete ``initialize``; the result is the agent's hello."""
        with self.lock:
            if self._proc is not None:
                raise RuntimeError(self._code("already_open"))
            self._fault, self._closing = None, False
        try:
            proc = subprocess.Popen(self._argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                    cwd=self._cwd, env=self._env, start_new_session=True)
        except OSError as exc:
            raise RuntimeError(self._code("start_failed")) from exc
        with self.lock:
            self._proc = proc
            try:
                self._born = _start_time(proc.pid)
            except OSError:  # exited at once; initialize reports it
                self._born = 0
            self._reader = threading.Thread(target=self._read_stdout, args=(proc,), daemon=True)
            self._reader.start()
            threading.Thread(target=self._drain_stderr, args=(proc.stderr,), daemon=True).start()
        try:
            hello = self.request("initialize", CLIENT, START_BUDGET)
        except BaseException as exc:
            self._release()
            if self.live:
                raise RuntimeError(self._code("open_failed_child_kept_running")) from exc
            raise
        if type(hello.get("protocolVersion")) is not int or not isinstance(hello.get("agentCapabilities"), dict):
            self._release()
            raise RuntimeError(self._code("agent_unsupported"))
        return hello

    def _release(self) -> None:
        try:
            self.close()
        except Exception:
            try:
                self.destroy()
            except Exception:
                pass

    def close(self) -> None:
        """Stop the child cooperatively and verify that it exited. A child that
        does not cooperate is left running and reported with ``TimeoutError``."""
        proc = self._proc
        if proc is None:
            return
        with self.lock:
            self._closing = True
        with self._io:
            try:
                proc.stdin.close()
            except OSError:
                pass
        try:
            proc.wait(timeout=CLOSE_BUDGET)
        except subprocess.TimeoutExpired:
            raise TimeoutError(self._code("close_unconfirmed")) from None
        self._reader.join(timeout=CLOSE_BUDGET)

    def destroy(self) -> None:
        """Emergency teardown: signal only the process group this transport
        started, and only while the leader's identity is intact."""
        proc = self._proc
        if proc is None:
            return
        if proc.poll() is None:
            if _start_time(proc.pid) != self._born:
                raise ProcessLookupError(self._code("child_identity_changed"))
            for number in (signal.SIGTERM, signal.SIGKILL):
                try:
                    os.killpg(proc.pid, number)
                except ProcessLookupError:
                    break
                try:
                    proc.wait(timeout=CLOSE_BUDGET)
                    break
                except subprocess.TimeoutExpired:
                    continue
        self._reader.join(timeout=CLOSE_BUDGET)

    # -- protocol

    def require(self) -> "Transport":
        """The transport of a child that is still running; any fault is raised again."""
        with self.lock:
            if self._fault is not None:
                raise self._fault
            if self._proc is None or self._proc.poll() is not None:
                raise ProcessLookupError(self._code("not_running"))
            return self

    def request(self, method: str, params: dict, timeout: float | None = None) -> dict:
        """One request and its ``result`` object. Without a timeout the wait
        ends only with the response, a fault or the child's exit."""
        self.require()
        slug = method.replace("/", "_")
        with self.lock:
            self._seq += 1
            request_id = self._seq
            self._pending.add(request_id)
        try:
            self._send({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params})
            with self.lock:
                self.wait(lambda: request_id in self._responses, timeout, slug + "_timeout")
                response = self._responses.pop(request_id)
        finally:
            with self.lock:
                self._pending.discard(request_id)
        if "error" in response:
            error = response["error"]
            raise Refused(self._code(slug + "_rejected"), error.get("code") if isinstance(error, dict) else None)
        if not isinstance(response.get("result"), dict):
            raise RuntimeError(self._code("protocol_invalid"))
        return response["result"]

    def notify(self, method: str, params: dict) -> None:
        self.require()
        self._send({"jsonrpc": "2.0", "method": method, "params": params})

    def wait(self, done, timeout: float | None, name: str) -> None:
        """Wait under ``lock`` for ``done``; a fault is raised and a timeout is ``<name>``."""
        end = None if timeout is None else time.monotonic() + timeout
        while not done():
            if self._fault is not None:
                raise self._fault
            if end is None:
                self.lock.wait()
                continue
            remaining = end - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(self._code(name))
            self.lock.wait(remaining)

    # -- internals

    def _send(self, message: dict) -> None:
        try:
            stream = self._proc.stdin
            with self._io:
                stream.write((json.dumps(message, allow_nan=False) + "\n").encode("ascii"))
                stream.flush()
        except (OSError, ValueError, AttributeError, UnicodeEncodeError):
            raise self._fail(RuntimeError(self._code("child_exited")))

    def _fail(self, fault: Exception) -> Exception:
        with self.lock:
            if self._fault is None:
                self._fault = fault
            self.lock.notify_all()
            return self._fault

    def _read_stdout(self, proc: subprocess.Popen) -> None:
        try:
            while True:
                raw = proc.stdout.readline(LINE_LIMIT + 1)
                if not raw:
                    raise RuntimeError(self._code("child_exited"))
                if len(raw) > LINE_LIMIT or not raw.endswith(b"\n"):
                    raise RuntimeError(self._code("protocol_invalid"))
                try:
                    message = json.loads(raw, parse_constant=_reject_constant)
                except ValueError:
                    message = None
                if not isinstance(message, dict):
                    raise RuntimeError(self._code("protocol_invalid"))
                if "method" not in message:
                    self._response(message)
                elif "id" in message:
                    self._serve(message)
                else:
                    with self.lock:
                        if not isinstance(message["method"], str):
                            raise RuntimeError(self._code("protocol_invalid"))
                        self._on_notification(message["method"], message.get("params"))
        except Exception as exc:
            self._fail(exc if isinstance(exc, RuntimeError) else RuntimeError(self._code("protocol_invalid")))

    def _response(self, message: dict) -> None:
        with self.lock:
            if type(message.get("id")) is int and message["id"] in self._pending:
                self._responses[message["id"]] = message
                self.lock.notify_all()

    def _serve(self, request: dict) -> None:
        """Answer an agent request without approving anything."""
        ident, method = request["id"], request["method"]
        if not isinstance(method, str) or not (type(ident) is int or isinstance(ident, str)):
            return  # cannot be answered, and nothing of ours waits on it
        with self.lock:
            self.dialogs += 1
        answer = ({"jsonrpc": "2.0", "id": ident, "result": _CANCELLED} if method == _PERMISSION
                  else {"jsonrpc": "2.0", "id": ident, "error": _UNSUPPORTED})
        try:
            self._send(answer)
        finally:
            with self.lock:
                self.dialogs -= 1

    @staticmethod
    def _drain_stderr(stream) -> None:
        # Diagnostics go to stderr. Drain it so the child never blocks; payloads are never kept.
        try:
            while stream.read(65536):
                pass
        except OSError:
            pass


__all__ = ["CLOSE_BUDGET", "CLIENT", "OPTION_KEYS", "Refused", "START_BUDGET", "Transport", "directory", "executable", "launch"]
