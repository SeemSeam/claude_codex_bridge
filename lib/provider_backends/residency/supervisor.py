"""Dedicated Linux residency supervisor for one agent's stdio provider child.

Launched by the provider launcher as the tmux pane process::

    exec python -I supervisor.py <lease> <signature> '<options json>'

The supervisor owns one Driver (``provider_backends/residency/<provider>.py``)
and the native child that driver starts, takes no interactive input and answers
JSON line control requests only from the mounted daemon named by the project
lease: same-uid peer with the lease's pid, mounted lease, actor, launch,
signature, daemon generation, project and cwd.

Phases reported by ``status``:

* ``cold``       ondemand start without a native session, or an ``auto`` start that
                 asked to open nothing while the guard binds no session; only
                 ``wake`` moves on.
* ``waking``     an open is in progress (no child yet), or a child restored by
                 ``wake`` is ready and waits for ``publish``.
* ``resident``   a verified child serves ``submit``/``poll``/``cancel``/``ack``.
* ``hibernated`` no child; the exact checkpoint is held for the next ``wake``.
* ``blocked``    the persisted guard cannot prove which native session exists;
                 nothing but ``status`` is accepted.

The guard (``<state_dir>/residency-guard.json``) binds the native session before
the supervisor accepts any work and follows every settled task.  A fresh
session may only be opened while no session is bound; afterwards every open, by
this or a replacement supervisor, must present exactly the recorded checkpoint,
so a lost pane never falls back to a blank session.  A bound session without a
durable checkpoint is ambiguous after a crash and blocks instead.  Hibernation
only closes the child cooperatively; nothing is ever killed to hibernate.

On a real terminal the pane shows the shared worker status (``pane.WorkerPane``),
refreshed by the control loop from what the supervisor already holds; nothing is
asked of the driver or the provider for it.  Without a terminal the renderer can write
to, the one-line banner is printed instead.  A paired native pane is different: while
the child owns the screen nothing is drawn over it, a confirmed cooperative sleep
leaves the child's last real frame as the display through wake preparation, a cold
pane that never showed Pi stays untouched, and only a diagnostic (a blocked guard, a
failed open or restore) is drawn whole again over the stale frame.  Mailbox workers
and unpaired terminals render every phase as before.

A launch that asks for the native terminal (``native_tui``, a Pi worker alone)
keeps the pane's keyboard: ``pi_tty.NativeTerminal`` reads it, the driver hands
it the child's PTY, and the supervisor opens the keyboard to the child only at a
resident transition (the daemon's ``publish``, or the launch's own open) once the
guard binds the session.  Nothing is drawn while the child owns the screen.  A
sleep refuses the child input before its last probe (``input_active`` when the
terminal saw input in flight or recent, ``draft_pending`` while the editor holds
unsent text) and gives it back when the close fails.  Keystrokes in a cold or
hibernated worker are held as a draft, and the terminal asks the mounted daemon
for its official ``project_residency`` ``wake`` on the first character typed
(or its wake key), never a prompt of this supervisor's; the draft reaches the
editor once as a bracketed paste.  A child that leaves on its user's own exit
returns the worker to hibernation under the history that exit left.
"""
from __future__ import annotations

from collections import OrderedDict, deque
import importlib
import json
import os
from pathlib import Path
import re
import secrets
import socket
import stat
import sys
import threading
import time

LIB = Path(__file__).resolve().parents[2]
if str(LIB) not in sys.path:
    sys.path.insert(0, str(LIB))

from provider_backends.residency import transport  # noqa: E402  (fixed repo lib path)

DRIVER_KEYS = ("provider", "actor", "cwd", "home", "state_dir", "argv")
OPTION_KEYS = frozenset(DRIVER_KEYS + ("socket", "launch", "mode", "project_id"))
# Private to the launch that asks for it: an ``auto`` worker opens nothing at start while the
# guard binds no native session. It reaches no sidecar and changes no mode.
COLD_IF_UNBOUND = "cold_if_unbound"
# Private to the launch that asks for it: a Pi worker keeps the pane's keyboard for Pi's own editor.
NATIVE_TUI = "native_tui"
NATIVE_PROVIDER = "pi"
COMMON = ("operation", "signature", "actor", "launch", "cwd", "generation", "project_id")
TASK_KEYS = ("runtime_instance_id", "session_id", "delivery_id")
OPERATIONS = {"status": (), "sleep": ("before", "born", "checkpoint"), "wake": ("checkpoint",),
              "publish": ("pid", "checkpoint"), "submit": TASK_KEYS + ("body", "reply"), "poll": TASK_KEYS,
              "cancel": TASK_KEYS, "ack": TASK_KEYS}
BODY_LIMIT = 1024 * 1024
TEXT_LIMIT = transport.FRAME_LIMIT // 2
HELD_LIMIT = 32
ACKED_LIMIT = 64
GUARD_NAME = "residency-guard.json"
GUARD_LIMIT = 65536
CHECKPOINT_LIMIT = 16384
CHILD_EXIT_GRACE_S = 10.0
SETTLE_S = 10.0  # a finished turn may need a moment before the driver reports the session idle
_PROVIDER = re.compile(r"[a-z][a-z0-9_]{0,31}")
_SIGNATURE = re.compile(r"[A-Za-z0-9_-]{8,128}")
_TOKEN = re.compile(r"[a-z][a-z0-9]*(?:_[a-z0-9]+)+")  # a driver's own snake_case code, never an id
_CLASS = re.compile(r"[A-Z][A-Za-z0-9]{1,40}")
_IDENTIFIER = re.compile(r"[^\x00-\x20\x7f]{1,256}")
_RELAY_DELAYS = (0.0, 0.002, 0.006, 0.014, 0.03, 0.062, 0.126, 0.254)
_WAITING = re.compile(r"opencode_residency_wait_[a-z_]{1,40}:[etoa]{0,4}:[0-9]{1,5}")  # a driver's bounded wait code


class _Cancelled(Exception):
    """A task was cancelled before it reached the native session."""


def _require(condition, code: str) -> None:
    if not condition:
        raise ValueError(code)


def _code(exc: BaseException) -> str:
    """A bounded reason code for the control socket and stderr.

    A driver message passes only when it already is a lowercase snake_case code.
    Anything else, in particular server text and interpolated ids, is reduced to
    the exception class, plus its numeric code or errno when it carries one.
    """
    text = str(exc)
    if len(text) <= 80 and _TOKEN.fullmatch(text) and not re.search(r"\d{7,}", text):
        return text
    name = type(exc).__name__
    if not _CLASS.fullmatch(name):
        return "DriverError"
    number = getattr(exc, "code", None)
    if type(number) is not int:
        number = getattr(exc, "errno", None)
    return f"{name}.{number}" if type(number) is int else name


def _identifier(value) -> bool:
    return isinstance(value, str) and _IDENTIFIER.fullmatch(value) is not None


def _flat(value, depth: int = 0) -> bool:
    """JSON scalars, and short lists/dicts of them: all a checkpoint extra may hold."""
    if value is None or type(value) in (bool, int, float, str):
        return True
    if depth >= 3:
        return False
    if isinstance(value, dict):
        return all(isinstance(key, str) and _flat(item, depth + 1) for key, item in value.items())
    return isinstance(value, list) and all(_flat(item, depth + 1) for item in value)


def _checkpoint(value) -> bool:
    """A durable native checkpoint: exact session, digest revision, flat JSON extras."""
    if not isinstance(value, dict) or not _identifier(value.get("session_id")):
        return False
    revision = value.get("revision")
    if not isinstance(revision, str) or len(revision) > 128 or not _flat(value):
        return False
    try:
        return len(json.dumps(value, separators=(",", ":")).encode()) <= CHECKPOINT_LIMIT
    except ValueError:
        return False

def _interactive(probe: dict) -> bool:
    """A native terminal child reports ``interactive`` with its activity generation and whether the
    editor holds unsent text; anything of that kind but whole is refused."""
    if "interactive" not in probe:
        return True
    return (probe["interactive"] is True and type(probe.get("activity")) is int and probe["activity"] >= 0
            and type(probe.get("editor_busy")) is bool)


def options(raw: str) -> dict:
    """Launch options; the provider environment is never part of them."""
    try:
        value = json.loads(raw)
    except ValueError:
        raise ValueError("options_invalid") from None
    _require(isinstance(value, dict) and set(OPTION_KEYS) <= set(value) <= OPTION_KEYS | {COLD_IF_UNBOUND, NATIVE_TUI},
             "options_keys")
    for key in ("provider", "actor", "launch", "project_id"):
        _require(_identifier(value[key]) and value[key].strip() == value[key], "options_" + key)
    for key in ("cwd", "home", "state_dir", "socket"):
        path = value[key]
        _require(isinstance(path, str) and os.path.isabs(path) and "\x00" not in path and len(path) <= 4096
                 and (key == "socket" or os.path.isdir(path)), "options_" + key)
    argv = value["argv"]
    _require(isinstance(argv, list) and 0 < len(argv) <= 256
             and all(isinstance(part, str) and part and "\x00" not in part for part in argv), "options_argv")
    _require(value["mode"] in ("auto", "ondemand"), "options_mode")
    _require(COLD_IF_UNBOUND not in value or value[COLD_IF_UNBOUND] is True, "options_cold_if_unbound")
    _require(NATIVE_TUI not in value or value[NATIVE_TUI] is True and value["provider"] == NATIVE_PROVIDER,
             "options_native_tui")
    return value


def load(provider: str, native: bool = False):
    """The driver module from the fixed repo lib path, only for a supported provider: the native
    terminal driver ``<provider>_native`` when the launch asked for it."""
    _require(isinstance(provider, str) and _PROVIDER.fullmatch(provider), "provider_name")
    from provider_backends.residency import policy

    _require(policy.supported(provider) is True, "provider_unsupported")
    _require(not native or provider == NATIVE_PROVIDER, "provider_not_native")
    try:
        module = importlib.import_module(f"provider_backends.residency.{provider}{'_native' if native else ''}")
    except ImportError as exc:
        raise ValueError("driver_unavailable") from exc
    _require(Path(module.__file__).resolve().parent == Path(__file__).resolve().parent
             and callable(getattr(module, "NativeDriver" if native else "Driver", None))
             and callable(getattr(module, "validate", None)), "driver_interface")
    return module


def remove_stale_socket(path):
    """Allow a replacement to reuse a private endpoint only after its owner exits."""
    transport.owner_directory(Path(path).parent)
    if os.path.lexists(path):
        info = Path(path).lstat()
        _require(stat.S_ISSOCK(info.st_mode) and info.st_uid == os.getuid(), "socket_path_busy")
        with socket.socket(socket.AF_UNIX) as probe:
            probe.settimeout(0.5)
            try:
                probe.connect(str(path))
            except ConnectionRefusedError:
                os.unlink(path)
            except OSError:
                raise ValueError("socket_path_busy") from None
            else:
                raise ValueError("socket_owner_alive")


def listen(path):
    """Bind the control socket; a dead predecessor's socket is removed, a live one is left alone."""
    remove_stale_socket(path)
    server = socket.socket(socket.AF_UNIX)
    try:
        server.bind(str(path))
        server.listen(8)
    except OSError:
        server.close()
        raise
    server.settimeout(1.0)
    return server


def read_lease(path) -> dict:
    info = Path(path).lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_size > 1024 * 1024:
        raise PermissionError("lease_invalid")
    lease = json.loads(Path(path).read_bytes())
    if (not isinstance(lease, dict) or type(lease.get("ccbd_pid")) is not int or lease["ccbd_pid"] <= 0
            or type(lease.get("generation")) is not int):
        raise PermissionError("lease_invalid")
    return lease


class Guard:
    """``<state_dir>/residency-guard.json``: the native session this agent owns.
    ``session_id`` is bound before any work is accepted, together with the
    launch ``signature``; ``checkpoint`` is the exact durable history and
    follows every settled task.  A bound session is only ever reopened under
    the configuration that created it; a new daemon generation changes nothing.
    """

    def __init__(self, state_dir: str, actor: str, project_id: str, signature: str) -> None:
        self.path = Path(state_dir) / GUARD_NAME
        self.actor, self.project_id, self.signature = actor, project_id, signature
        self.phase = None
        self.session = None
        self.checkpoint = None
        self.acked: deque = deque(maxlen=ACKED_LIMIT)

    def load(self):
        """The predecessor's record, or None when no native session is bound."""
        try:
            info = self.path.lstat()
        except FileNotFoundError:
            return None
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_size > GUARD_LIMIT:
            raise ValueError("guard_invalid")
        try:
            data = json.loads(self.path.read_bytes())
        except ValueError:
            raise ValueError("guard_invalid") from None
        _require(isinstance(data, dict), "guard_invalid")
        session, checkpoint = data.get("session_id"), data.get("checkpoint")
        valid = (type(data.get("version")) is int and data["version"] == 1
                 and data.get("actor") == self.actor and data.get("project_id") == self.project_id
                 and (session is None or isinstance(data.get("signature"), str))
                 and data.get("phase") in ("opening", "resident", "hibernated")
                 and (session is None or _identifier(session))
                 and (checkpoint is None or _checkpoint(checkpoint))
                 and (checkpoint is None or session == checkpoint["session_id"])
                 and (data["phase"] != "hibernated" or checkpoint is not None)
                 and isinstance(data.get("acked"), list) and len(data["acked"]) <= ACKED_LIMIT
                 and all(_identifier(item) for item in data["acked"]))
        if not valid:
            raise ValueError("guard_invalid")
        if session is not None:
            # A bound session belongs to the exact launch configuration that created it.
            _require(data["signature"] == self.signature, "guard_signature")
        self.phase, self.session, self.checkpoint = data["phase"], session, checkpoint
        self.acked = deque(data["acked"], maxlen=ACKED_LIMIT)
        return data

    def save(self, phase: str, checkpoint, session, acked) -> None:
        """Replace the record completely or not at all."""
        transport.atomic_json(self.path, dict(version=1, actor=self.actor, project_id=self.project_id,
                                              signature=self.signature, phase=phase,
                                              session_id=session, checkpoint=checkpoint, acked=list(acked)))
        self.phase, self.session, self.checkpoint = phase, session, checkpoint


class _Instance:
    """One native child: the driver's pid with its kernel start time and a per-open nonce."""

    __slots__ = ("id", "fresh", "by_wake", "child", "born", "group")

    def __init__(self, fresh: bool, by_wake: bool, child: int, born: int, group: int) -> None:
        self.id = secrets.token_hex(32)
        self.fresh, self.by_wake, self.child, self.born, self.group = fresh, by_wake, child, born, group


class _Task:
    __slots__ = ("delivery_id", "body", "reply", "session_id", "instance", "idle_at_submit", "state", "text",
                 "error", "cancel_requested", "entered", "done")

    def __init__(self, delivery_id: str, body: str, reply: bool, session_id: str, instance: _Instance,
                 idle_at_submit: bool) -> None:
        self.delivery_id, self.body, self.reply = delivery_id, body, reply
        self.session_id, self.instance, self.idle_at_submit = session_id, instance.id, idle_at_submit
        self.state, self.text, self.error = "running", "", ""
        self.cancel_requested = False
        self.entered = False
        self.done = threading.Event()


class Supervisor:
    def __init__(self, driver, opts: dict, lease, signature: str, factory=None, pane=None, terminal=None) -> None:
        _require(_SIGNATURE.fullmatch(signature) is not None, "signature_invalid")
        self.driver = driver  # serves the first open; ``factory`` builds one for every later open
        self.factory = factory
        self.used = False
        self.lease_path = Path(lease)
        self.signature = signature
        self.actor, self.launch, self.project_id = opts["actor"], opts["launch"], opts["project_id"]
        self.cwd, self.mode = opts["cwd"], opts["mode"]
        self.cold_if_unbound = opts.get(COLD_IF_UNBOUND) is True
        self.guard = Guard(opts["state_dir"], self.actor, self.project_id, signature)
        self.lock = threading.Lock()
        self.cond = threading.Condition(self.lock)
        self.phase, self.detail = "cold", ""
        self.retired_instance: _Instance | None = None
        self.opening = False
        self.instance: _Instance | None = None
        self.checkpoint = None  # held for the native session; None until its history is durable
        self.session = None  # bound in the guard before any work is accepted
        self.proven = False  # the held checkpoint was read from durable native history
        self.tasks: OrderedDict = OrderedDict()  # delivery_id -> _Task, held until ack
        self.fatal = False
        self.pane = pane  # the shared terminal status pane; None (every unit instance) shows nothing
        self.outcome = None  # the last settled task's state, kept after its ack
        self.quiescing = False  # a sleep is closing its child; only that request's own refresh can show it
        self.terminal = terminal  # the native terminal relay; None (every mailbox worker) never touches a keyboard
        self._native_screen = False  # what the last refresh saw: Pi's own screen, live or retained, on the terminal
        self._retained = False  # a confirmed cooperative sleep left the child's last frame as the display

    # -- lifecycle -----------------------------------------------------------

    def start(self) -> None:
        """Bind the predecessor's record; auto mode opens the native session at launch, unless the
        launch asked to stay cold while no session is bound."""
        if self.terminal is not None:
            self.terminal.start()  # the pane's keyboard is read from here on, before the first frame
        try:
            data = self.guard.load()
        except (OSError, ValueError) as exc:
            self.phase, self.detail = "blocked", _code(exc)
            return
        if data is not None and data["session_id"] is not None:
            self.session, self.checkpoint = data["session_id"], data["checkpoint"]
            self.proven = self.checkpoint is not None
        if self.session is not None and self.checkpoint is None:
            # Work was accepted on a session whose history cannot be proven.
            self.phase, self.detail = "blocked", "guard_ambiguous"
        elif self.mode == "ondemand" or (self.cold_if_unbound and self.session is None):
            # Nothing is bound, so the first wake opens the session; a bound one is still opened at launch.
            self.phase = "hibernated" if self.checkpoint is not None else "cold"
        else:
            self._launch_open(self.checkpoint, by_wake=False, proven=True)

    def _launch_open(self, checkpoint, by_wake: bool, proven: bool) -> None:
        with self.lock:
            self.opening, self.phase, self.detail = True, "waking", ""
            self.checkpoint = checkpoint
            self.proven = proven
            self.session = checkpoint["session_id"] if checkpoint is not None else None
        threading.Thread(target=self._open, args=(checkpoint, by_wake), name="residency-open", daemon=True).start()

    def _renew_driver(self) -> None:
        """A driver serves one open. Every later open gets a fresh one from the factory,
        and only once no child of the previous one is left."""
        with self.lock:
            first, self.used = not self.used, True
        if first or self.factory is None:
            return
        if self.instance is not None or transport.children(os.getpid()):
            raise ValueError("driver_still_open")
        self.driver = self.factory()

    def _open(self, checkpoint, by_wake: bool) -> None:
        try:
            self._renew_driver()
        except Exception as exc:
            self._open_failed(checkpoint, exc, set())
            return
        before = transport.children(os.getpid())
        try:
            self.guard.save("opening", checkpoint if self.proven else None, self.session if self.proven else None,
                            self._acked())
            self.driver.open(checkpoint)
            probe = self.driver.probe()
            _require(isinstance(probe, dict) and type(probe.get("pid")) is int and probe["pid"] > 0, "probe_invalid")
            child = probe["pid"]
            ppid, born = transport.process(child)
            _require(ppid == os.getpid(), "child_foreign")
            instance = _Instance(checkpoint is None, by_wake, child, born, os.getpgid(child))
            probe = self._probe(instance)
            if checkpoint is not None:
                _require(probe["session_id"] == checkpoint["session_id"]
                         and probe["revision"] == checkpoint["revision"], "revision_mismatch")
            durable = self._durable(probe)
            # The session is bound before the supervisor can accept any work.
            self.guard.save("resident", durable, probe["session_id"], self._acked())
            with self.lock:
                self.proven = True
                self.instance, self.opening = instance, False
                self.checkpoint, self.session = durable or checkpoint, probe["session_id"]
                self.phase = "waking" if by_wake else "resident"
                self.detail = ""
                if not by_wake:
                    self._hand_over()  # no daemon publishes this instance: the guard's binding opens the keyboard
        except BaseException as exc:
            self._open_failed(checkpoint, exc, before)

    def _open_failed(self, checkpoint, exc: BaseException, before) -> None:
        self._abandon(before)
        if self.terminal is not None:
            self.terminal.discard_frame()  # a diagnostic replaces whatever frame the sleep retained
        with self.lock:
            self.opening, self.detail = False, "open_failed:" + _code(exc)
            # A failed open or restore may not leave a stale frame standing in for the session.
            self._retained = False
            if checkpoint is None or not self.proven:
                # Nothing native was proven: a daemon checkpoint the driver rejected leaves no record.
                self.phase, self.checkpoint, self.session = "cold", None, None
            else:
                self.phase = "hibernated"
                try:
                    self.guard.save("hibernated", checkpoint, checkpoint["session_id"], list(self.guard.acked))
                except OSError:
                    pass

    def _abandon(self, before) -> None:
        """After a failed open no child may survive; only the driver's own teardown is used."""
        try:
            self.driver.close()
        except Exception:
            self._destroy()
        if transport.children(os.getpid()) - before:
            self._destroy()
        if transport.children(os.getpid()) - before:
            print("residency supervisor: child processes remained after a failed open", file=sys.stderr,
                  flush=True)
            self.fatal = True

    def _destroy(self) -> None:
        destroy = getattr(self.driver, "destroy", None)
        if callable(destroy):
            try:
                destroy()
            except Exception:
                pass

    def shutdown(self) -> None:
        """Final teardown: a live task is cancelled, never killed; no idle child may outlive us."""
        try:
            with self.lock:
                running = [task for task in self.tasks.values() if task.state == "running"]
            for task in running:
                with self.lock:
                    task.cancel_requested = True
                self._relay(task)
            self._settle(CHILD_EXIT_GRACE_S)
            with self.lock:
                instance, live = self.instance, any(task.state == "running" for task in self.tasks.values())
            if instance is None or live:
                return
            try:
                self.driver.close()
            except Exception:
                self._destroy()
            if self._alive(instance):
                print("residency supervisor: native child still running after shutdown", file=sys.stderr, flush=True)
            elif self.terminal is not None:
                self._keep()  # the last history the native child wrote is what a replacement restores
        finally:
            self._retained = False  # final teardown: this supervisor's display ownership ends here
            if self.terminal is not None:
                self.terminal.close()  # the pane's terminal is the user's again

    def _watch(self) -> None:
        """A lost child ends the supervisor, or returns an unpublished restore to hibernation; a native
        child that left on its user's own exit leaves the worker sleeping under its final history."""
        with self.lock:
            instance, opening, phase = self.instance, self.opening, self.phase
        if instance is None or opening or self._alive(instance):
            return
        if phase == "waking":  # restored child died before publish; the checkpoint stays held
            with self.lock:
                if self.instance is instance:
                    self.instance, self.phase = None, "hibernated"
                    self._retained = False  # the frame a restore was preparing to replace is gone with it
                    if self.checkpoint is not None:
                        try:
                            self.guard.save("hibernated", self.checkpoint, self.session, self._acked())
                        except OSError:
                            pass
            if self.terminal is not None:
                self._release()  # its screen is gone with it: the pane must be able to draw again
            return
        self._settle(CHILD_EXIT_GRACE_S)
        if self.terminal is None:
            raise SystemExit("native child exited unexpectedly")
        self._departed(instance)

    def serve(self, server) -> None:
        while not self.fatal:
            self._watch()
            self._refresh()
            try:
                conn, _ = server.accept()
            except (socket.timeout, InterruptedError):
                continue
            except OSError:
                time.sleep(0.05)
                continue
            with conn:
                conn.settimeout(5)
                result = self.answer(conn)
                try:
                    transport.send(conn, result)
                except OSError:
                    pass  # A replacement daemon can query the committed phase.

        if self.fatal:
            raise SystemExit(1)

    def _refresh(self) -> None:
        """Show the pane what the supervisor holds.  The driver is never asked for it, and no
        lock is kept while the terminal is written.  A native child owns the screen while it runs:
        nothing is drawn over it, and the last real frame of a confirmed cooperative sleep stays
        the display through wake preparation, until a new child actually takes over.  A paired
        native pane that never showed Pi stays untouched too.  Only a diagnostic the sidebar
        cannot convey (a blocked guard, a failed open or restore) draws again, whole, over the
        stale frame.  Mailbox workers and unpaired terminals render every phase as before."""
        if self.pane is None:
            return
        active = self.terminal is not None and self.terminal.active
        native = self.terminal is not None and self.terminal.enabled
        if active:
            with self.lock:
                self._retained = False  # a real child owns the screen again
            self._native_screen = True
            return
        if native:
            with self.lock:
                retained = self._retained
            if retained:
                return  # the retained frame is the display: no reset, no placeholder
        if self._native_screen:
            # Pi's screen is really gone (its own exit, a lost or failed restore): the pane
            # draws whole again once it may draw at all.
            self._native_screen = False
            self.pane.reset()
        with self.lock:
            phase = "quiescing" if self.quiescing else self.phase
            busy = any(task.state == "running" for task in self.tasks.values())
            if self.phase == "blocked":
                saved = None  # a guard that cannot be proven says nothing, not even that the session is new
            else:
                # A daemon's checkpoint stays unproven until its open verified it against native history.
                saved = None if self.checkpoint is not None and not self.proven else self.checkpoint is not None
            outcome = self.outcome
            # A paired native pane without a diagnostic stays with Pi's own screen, or nothing at all.
            if native and phase != "blocked" and not self.detail:
                return
        self.pane.update(phase, busy=busy, saved=saved, outcome=outcome)

    def answer(self, conn) -> dict:
        """One request, one response; a refusal is a reason code and nothing else."""
        try:
            return self.handle(conn)
        except PermissionError:
            return {"error": "denied"}
        except (OSError, ValueError, KeyError, TypeError, RuntimeError, ProcessLookupError) as exc:
            return {"error": _code(exc)}

    # -- request boundary ------------------------------------------------------

    def handle(self, conn) -> dict:
        request = transport.receive(conn)
        lease = read_lease(self.lease_path)
        if transport.peer(conn) != lease["ccbd_pid"] or lease.get("mount_state") != "mounted":
            raise PermissionError("denied")
        self._authenticate(request, lease)
        return getattr(self, "_" + request["operation"])(request)

    def _authenticate(self, request, lease) -> None:
        _require(isinstance(request, dict) and isinstance(request.get("operation"), str), "request_invalid")
        operation = request["operation"]
        _require(operation in OPERATIONS and set(request) == set(COMMON) | {"operation"} | set(OPERATIONS[operation]),
                 "request_fields")
        _require(all(isinstance(request[key], str) for key in ("signature", "actor", "launch", "cwd", "project_id"))
                 and type(request["generation"]) is int, "request_fields")
        if request["actor"] != self.actor or request["launch"] != self.launch:
            raise PermissionError("denied")
        if (request["signature"] != self.signature or request["generation"] != lease["generation"]
                or request["project_id"] != self.project_id or lease.get("project_id") != self.project_id
                or request["cwd"] != self.cwd):
            raise PermissionError("denied")

    # -- residency ---------------------------------------------------------------

    def _status(self, request) -> dict:
        with self.lock:
            instance, phase = self.instance, self.phase
            if instance is None:
                retired = self.retired_instance
                processes_left = retired is not None and self._leftover(retired)
                if retired is not None and not processes_left:
                    self.retired_instance = None
                return dict(phase=phase, child=None, born=None, probe=self._rest_probe(), checkpoint=self.checkpoint,
                            detail='processes_left' if processes_left else self.detail, native_frame_retained=self._retained,
                            mailbox_only=self.terminal is None)
            probe = self._probe(instance)
            self._record(instance, probe)
            result = dict(phase=phase, child=instance.child, born=instance.born, probe=probe,
                          checkpoint=self.checkpoint, detail=self.detail)
            waiting = self._waiting()
            if waiting:
                result["waiting"] = waiting  # only while a task runs, only in the exact code format
            return result


    def _waiting(self) -> str:
        """The driver's bounded wait code for the running task; anything else stays private."""
        if not any(task.state == "running" for task in self.tasks.values()):
            return ""
        waiting = getattr(self.driver, "waiting", None)
        if not callable(waiting):
            return ""
        try:
            code = waiting()
        except Exception:
            return ""
        return code if isinstance(code, str) and _WAITING.fullmatch(code) else ""


    def _sleep(self, request) -> dict:
        terminal = self.terminal
        with self.lock:
            _require(self.phase == "resident" and self.instance is not None, "transition_denied")
            instance = self.instance
            _require(not self.tasks, "task_unacked")  # nothing in flight, nothing unacknowledged
            _require(type(request["born"]) is int and request["born"] == instance.born, "born_mismatch")
            frozen = False
            try:
                if terminal is not None:
                    # The keyboard stops here, before the last look at the child: nothing typed while it
                    # closes reaches the leaving session, and input in flight or just now refuses the sleep.
                    frozen = terminal.freeze()
                    _require(frozen, "input_active")
                probe = self._probe(instance)
                _require(probe["idle"] is True, "not_idle")
                _require(probe.get("editor_busy") is not True, "draft_pending")  # an unsent draft is not slept away
                _require(request["before"] == probe, "probe_changed")
                checkpoint = self._durable(probe)
                _require(checkpoint is not None, "not_durable")
                _require(request["checkpoint"] == checkpoint, "checkpoint_mismatch")
                self.guard.save("hibernated", checkpoint, checkpoint["session_id"], self._acked())
                self.checkpoint, self.session = checkpoint, checkpoint["session_id"]
                self.proven = True
                self.quiescing = True
            except BaseException:
                if frozen:
                    terminal.thaw()
                raise
        self._refresh()  # the control loop is busy inside this request and cannot show the close itself
        try:
            self.driver.close()
        except Exception as exc:
            self._resume(checkpoint)
            if frozen:
                terminal.thaw()  # the child stays, so its keyboard is its own again
            raise ValueError("close_unconfirmed" if isinstance(exc, TimeoutError) else "close_refused") from None
        if self._alive(instance):
            self._resume(checkpoint)
            if frozen:
                terminal.thaw()
            raise ValueError("child_alive")
        processes_left = self._leftover(instance)
        with self.lock:
            self.instance, self.phase, self.quiescing = None, "hibernated", False
            self.retired_instance = instance if processes_left else None
            if frozen and terminal.enabled:
                # The pane keeps the child's last real frame until a new child actually takes
                # over; nothing here is ever persisted into the guard.
                self._retained = True
        return dict(phase="hibernated", child=None, born=None, probe=self._rest_probe(), checkpoint=checkpoint,
                    detail="processes_left" if processes_left else "")

    def _resume(self, checkpoint) -> None:
        with self.lock:
            self.quiescing = False
            try:
                self.guard.save("resident", checkpoint, checkpoint["session_id"], self._acked())
            except OSError:
                pass

    def _wake(self, request) -> dict:
        checkpoint = request["checkpoint"]
        _require(checkpoint is None or _checkpoint(checkpoint), "checkpoint_invalid")
        with self.lock:
            _require(self.phase in ("hibernated", "cold"), "transition_denied")
            proven = self.phase == "hibernated"
            if proven:
                _require(checkpoint == self.checkpoint, "checkpoint_mismatch")
            retired = self.retired_instance
            _require(retired is None or not self._leftover(retired), "processes_left")
            self.retired_instance = None
        self._launch_open(checkpoint, by_wake=True, proven=proven)
        return dict(phase="waking", child=None, born=None, probe=self._rest_probe(), checkpoint=checkpoint, detail="")

    def _publish(self, request) -> dict:
        checkpoint = request["checkpoint"]
        with self.lock:
            _require(self.phase == "waking" and not self.opening and self.instance is not None
                     and self.instance.by_wake, "transition_denied")
            instance = self.instance
            _require(checkpoint == self.checkpoint, "checkpoint_mismatch")
            _require(type(request["pid"]) is int and request["pid"] == instance.child, "wrong_wake")
            probe = self._probe(instance)
            if checkpoint is not None:
                _require(probe["session_id"] == checkpoint["session_id"]
                         and probe["revision"] == checkpoint["revision"], "checkpoint_mismatch")
            _require(probe["idle"] is True or checkpoint is None and instance.fresh
                     and probe.get("ingress_ready") is True, "not_ready")
            self.phase = "resident"
            self._hand_over()
        return dict(phase="resident", child=instance.child, born=instance.born, probe=probe, checkpoint=checkpoint,
                    detail="")

    # -- tasks -----------------------------------------------------------------

    def _submit(self, request) -> dict:
        body, reply = request["body"], request["reply"]
        _require(isinstance(body, str) and body.strip() and len(body.encode("utf-8", "replace")) <= BODY_LIMIT,
                 "body_invalid")
        _require(type(reply) is bool, "reply_invalid")
        _require(_identifier(request["delivery_id"]), "delivery_id_invalid")
        with self.lock:
            _require(self.phase == "resident" and self.instance is not None, "transition_denied")
            instance = self.instance
            _require(request["runtime_instance_id"] == instance.id, "instance_mismatch")
            _require(request["delivery_id"] not in self.tasks and request["delivery_id"] not in self.guard.acked,
                     "delivery_replayed")
            _require(all(task.state != "running" for task in self.tasks.values()), "task_in_flight")
            probe = self._probe(instance)
            _require(request["session_id"] == probe["session_id"], "session_mismatch")
            # Fresh-only ingress: an unpersisted session that the driver reports ready may
            # receive work; a restored or otherwise unreadable session must be idle.
            ready = probe["idle"] is True or instance.fresh and self.checkpoint is None \
                and probe.get("ingress_ready") is True
            _require(ready, "not_ready")
            # An unsent draft in the native editor holds the session: a prompt over it would be refused natively.
            _require(probe.get("editor_busy") is not True, "not_ready")
            _require(self.session == probe["session_id"], "session_unbound")
            task = _Task(request["delivery_id"], body, reply, probe["session_id"], instance, probe["idle"] is True)
            self.tasks[task.delivery_id] = task
            while len(self.tasks) > HELD_LIMIT:  # oldest held result first, never a running task
                self.tasks.pop(next(key for key, held in self.tasks.items() if held.state != "running"))
            threading.Thread(target=self._execute, args=(task,), name="residency-task", daemon=True).start()
        return self._result(task)

    def _execute(self, task: _Task) -> None:
        state, text, error = "failed", "", ""
        instance = None
        try:
            with self.lock:
                task.entered = True
                cancelled = task.cancel_requested
                instance = self.instance
            if cancelled:
                raise _Cancelled
            text = self.driver.run(task.body, delivery_id=task.delivery_id, reply=task.reply)
            _require(isinstance(text, str), "result_invalid")
            _require(len(text.encode("utf-8", "replace")) <= TEXT_LIMIT, "text_too_large")
            # The turn is native history now: its checkpoint is recorded before any
            # poll or ack can see success, so a crash never leaves it unrecorded.
            _require(instance is not None, "child_lost")
            self._record_turn(instance)
            state = "completed"
        except _Cancelled:
            state = "cancelled"
        except Exception as exc:
            with self.lock:
                cancelled = task.cancel_requested
            if cancelled:
                state = "cancelled"
            else:
                error = _code(exc)
        finally:
            if state == "cancelled" and instance is not None:
                try:
                    self._record_turn(instance, wait=False)  # an interrupted turn is history too
                except Exception:
                    pass  # The next status records it once the session is idle.
            text = text if state == "completed" else ""
            with self.cond:
                self.outcome = state
                task.state, task.text, task.error = state, text, error
                task.done.set()
                self.cond.notify_all()

    def _task(self, request):
        _require(_identifier(request["delivery_id"]), "delivery_id_invalid")
        with self.lock:
            task = self.tasks.get(request["delivery_id"])
        if task is not None:
            _require(request["runtime_instance_id"] == task.instance and request["session_id"] == task.session_id,
                     "task_mismatch")
        return task

    def _poll(self, request) -> dict:
        task = self._task(request)
        return self._result(task) if task is not None else self._unknown(request)

    def _cancel(self, request) -> dict:
        task = self._task(request)
        if task is None:
            return self._unknown(request)
        with self.lock:
            running = task.state == "running"
            if running:
                task.cancel_requested = True
        if running:
            self._relay(task)
        return self._result(task)

    def _ack(self, request) -> dict:
        task = self._task(request)
        if task is None:
            return self._unknown(request)
        with self.lock:
            _require(task.state != "running", "task_running")
            del self.tasks[task.delivery_id]
            self.guard.acked.append(task.delivery_id)
            try:
                self.guard.save(self.guard.phase, self.checkpoint, self.session, self._acked())
            except OSError:
                pass  # The in-memory receipt still holds for this supervisor.
        return dict(state="acked", session_id=task.session_id, runtime_instance_id=task.instance,
                    delivery_id=task.delivery_id)

    def _relay(self, task: _Task) -> None:
        """Interrupt exactly ``task``. The driver registers it inside ``run()``, so the first
        request may precede registration; repeat briefly while the task is still the only one."""
        for delay in _RELAY_DELAYS:
            time.sleep(delay)
            with self.lock:
                if task.state != "running":
                    return
                try:
                    self.driver.cancel()
                except Exception:
                    return  # The driver reports the fault to the running task.
            if task.idle_at_submit and not self._busy():
                return

    def _settle(self, timeout: float) -> None:
        with self.cond:
            self.cond.wait_for(lambda: all(task.state != "running" for task in self.tasks.values()), timeout)

    # -- native state ------------------------------------------------------------

    def _probe(self, instance: _Instance) -> dict:
        """The driver's view of a child whose kernel identity is still the recorded one."""
        if transport.process(instance.child) != (os.getpid(), instance.born):
            raise ProcessLookupError("child_lost")
        probe = self.driver.probe()
        if (not isinstance(probe, dict) or not _identifier(probe.get("session_id"))
                or not isinstance(probe.get("revision"), str) or len(probe["revision"]) > 128
                or type(probe.get("idle")) is not bool or not isinstance(probe.get("reason"), str)
                or type(probe.get("pid")) is not int or probe["pid"] != instance.child or not _interactive(probe)):
            raise ValueError("probe_invalid")
        return dict(probe, runtime_instance_id=instance.id)

    def _durable(self, probe: dict):
        """The native checkpoint, only when the session is idle and its history is durable."""
        if probe["idle"] is not True:
            return None
        try:
            extra = self.driver.checkpoint()
        except Exception:
            return None
        if (not isinstance(extra, dict)
                or extra.get("session_id", probe["session_id"]) != probe["session_id"]
                or extra.get("revision", probe["revision"]) != probe["revision"]):
            return None
        checkpoint = dict(extra, session_id=probe["session_id"], revision=probe["revision"])
        return checkpoint if _checkpoint(checkpoint) else None

    def _record(self, instance: _Instance, probe: dict) -> None:
        """Hold and persist the durable checkpoint of an idle session (caller holds the lock)."""
        durable = self._durable(probe)
        if durable is not None and durable != self.checkpoint:
            self.checkpoint, self.session = durable, durable["session_id"]
            try:
                self.guard.save("resident", durable, durable["session_id"], self._acked())
            except OSError:
                pass  # Held in memory; the next status repeats it.

    def _record_turn(self, instance: _Instance, wait: bool = True) -> None:
        """Hold and persist the checkpoint of the turn that just ended. Until the driver
        reports the session idle its revision is ambiguous, so this fails closed."""
        deadline = time.monotonic() + SETTLE_S
        while True:
            with self.lock:
                _require(self.instance is instance, "child_lost")
                durable = self._durable(self._probe(instance))
                if durable is not None:
                    try:
                        self.guard.save("resident", durable, durable["session_id"], self._acked())
                    except OSError:
                        raise ValueError("checkpoint_unwritable") from None
                    self.checkpoint, self.session, self.proven = durable, durable["session_id"], True
                    return
            _require(wait and time.monotonic() < deadline, "checkpoint_unrecorded")
            time.sleep(0.05)

    def _alive(self, instance: _Instance) -> bool:
        try:
            return transport.process(instance.child) == (os.getpid(), instance.born)
        except ProcessLookupError:
            return False

    def _busy(self) -> bool:
        try:
            with self.lock:
                instance = self.instance
            return instance is not None and self._probe(instance)["idle"] is False
        except (OSError, ValueError, RuntimeError, ProcessLookupError):
            return True

    def _leftover(self, instance: _Instance) -> bool:
        return instance.group == instance.child and transport.live_group(instance.group)

    def _rest_probe(self) -> dict:
        """Without a child the probe names the phase and the held checkpoint."""
        checkpoint = self.checkpoint
        return dict(session_id=checkpoint["session_id"] if checkpoint else "", revision=checkpoint["revision"]
                    if checkpoint else "", idle=False, reason=self.phase, pid=None, runtime_instance_id="")

    def _result(self, task: _Task) -> dict:
        result = dict(state=task.state, text=task.text, session_id=task.session_id,
                      runtime_instance_id=task.instance, delivery_id=task.delivery_id)
        if task.error:
            result["error"] = task.error
        return result

    def _unknown(self, request) -> dict:
        return dict(state="unknown", text="", session_id=request["session_id"],
                    runtime_instance_id=request["runtime_instance_id"], delivery_id=request["delivery_id"])

    def _acked(self) -> list:
        return list(self.guard.acked)

    # -- the native terminal ------------------------------------------------------

    def _hand_over(self) -> None:
        """The keyboard is the native child's own from here on and the waiting draft is pasted once
        (caller holds the lock; the guard already binds the session, so no draft reaches an unbound one)."""
        if self.terminal is not None:
            self.terminal.publish()

    def _after_exit(self):
        """What the guard keeps once the native child left on its own: the history the driver proves
        on disk, else what was held (nothing when nothing was ever written); False when a bound
        session's history cannot be proven."""
        try:
            extra = self.driver.final()
        except Exception:
            return self.checkpoint if self.checkpoint is not None else False
        if extra is None:
            return self.checkpoint
        checkpoint = dict(extra, session_id=self.session)
        if extra.get("session_id", self.session) != self.session or not _checkpoint(checkpoint):
            return False
        return checkpoint

    def _keep(self) -> None:
        """A native child closed for the last time: the history it left on disk, once the driver proves
        it, is what the guard names from now on; anything unproven leaves the record as it is."""
        checkpoint = self._after_exit()
        if checkpoint in (None, False) or checkpoint == self.checkpoint:
            return
        try:
            self.guard.save(self.guard.phase, checkpoint, checkpoint["session_id"], self._acked())
        except OSError:
            pass  # Held in memory only; a replacement reads what the guard last said.
        self.checkpoint, self.session = checkpoint, checkpoint["session_id"]

    def _release(self) -> None:
        """The native child is gone already: the driver's own teardown reaps it, detaches the terminal
        and closes its descriptors."""
        try:
            self.driver.close()
        except Exception:
            self._destroy()

    def _departed(self, instance: _Instance) -> None:
        """The native child left on its user's own exit. The worker sleeps on under the history that
        exit left: exactly what the next wake, task or replacement restores."""
        self._release()
        with self.lock:
            if self.instance is not instance:
                return
            self._retained = False  # a user's own exit is no cooperative sleep: nothing is preserved
            checkpoint = self._after_exit()
            if checkpoint is False:  # history that cannot be proven: the record stays as a crash leaves it
                self.instance, self.phase, self.detail = None, "blocked", "exit_unproven"
                return
            session = checkpoint["session_id"] if checkpoint is not None else None
            phase = "hibernated" if checkpoint is not None else "cold"
            try:
                self.guard.save("hibernated" if checkpoint is not None else "opening", checkpoint, session,
                                self._acked())
            except OSError:
                pass  # Held in memory; a replacement reads what the guard last said.
            self.instance, self.phase, self.detail = None, phase, ""
            self.checkpoint, self.session, self.proven = checkpoint, session, checkpoint is not None


def status_pane(opts: dict, terminal=None):
    """The shared worker status pane on a pane terminal; None once the one-line banner went to a
    pipe, a dumb terminal or a terminal the renderer cannot write to.  ``terminal`` is the native
    relay of the launch: its keyboard guidance shows only while that relay is enabled.

    The renderer is imported only here: nothing terminal-related is loaded without a
    terminal, and the package path resolves under ``python -I``.
    """
    native = terminal is not None and terminal.enabled is True
    banner = (f"CCB residency supervisor — {opts['provider']} native mailbox + terminal" if native
              else f"CCB residency supervisor — {opts['provider']} native mailbox only")
    if not sys.stdout.isatty() or os.environ.get("TERM", "").strip().lower() in ("", "dumb"):
        print(banner, flush=True)
        return None
    from provider_backends.residency.pane import WorkerPane

    pane = WorkerPane(actor=opts["actor"], provider=opts["provider"], mode=opts["mode"], native=native)
    if not pane.enabled:  # a terminal the renderer cannot write to, such as a non-UTF-8 locale
        print(banner, flush=True)
        return None
    return pane


def main(argv=None) -> int:
    import signal

    def stop(*_) -> None:
        raise SystemExit(0)

    argv = sys.argv[1:] if argv is None else argv
    for number in (signal.SIGHUP, signal.SIGTERM):
        signal.signal(number, stop)
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    supervisor = None
    try:
        if len(argv) != 3:
            print("usage: python -I supervisor.py <lease> <signature> '<options json>'", file=sys.stderr)
            return 2
        opts = options(argv[2])
        native = opts.get(NATIVE_TUI) is True
        module = load(opts["provider"], native)
        module.validate(opts["argv"])
        _require(read_lease(argv[0]).get("project_id") == opts["project_id"], "lease_project")
        server = listen(opts["socket"])
    except (OSError, ValueError) as exc:
        print("residency supervisor: " + _code(exc), file=sys.stderr, flush=True)
        return 2
    try:
        os.chdir(opts["cwd"])
        driver_options = dict({key: opts[key] for key in DRIVER_KEYS}, env=dict(os.environ))
        if native:
            terminal = importlib.import_module("provider_backends.residency.pi_tty").NativeTerminal(
                dict(opts, lease=argv[0]))
            build = lambda: module.NativeDriver(dict(driver_options), terminal)
        else:
            terminal, build = None, lambda: module.Driver(dict(driver_options))
        pane = status_pane(opts, terminal)
        driver = build()  # validated here; it serves the first open
        supervisor = Supervisor(driver, opts, argv[0], argv[1], factory=build, pane=pane, terminal=terminal)
        supervisor.start()
        supervisor.serve(server)
        return 1 if supervisor.fatal else 0
    finally:
        if supervisor is not None:
            supervisor.shutdown()
        server.close()
        try:
            os.unlink(opts["socket"])
        except OSError:
            pass


if __name__ == "__main__":
    raise SystemExit(main())
