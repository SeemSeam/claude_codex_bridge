"""Native Pi driver against a scripted ``pi`` stand-in that is a real terminal child.

The stand-in is what the native child is: a session leader whose controlling
terminal is the PTY it was started on, speaking Pi's JSON-lines protocol on the
private descriptor it inherited as ``CCB_PI_CONTROL_FD`` instead of on stdio.
The scenario always rides an installed-style ``pi`` wrapper, a Python script
that ``execvp``s the CLI, to prove the descriptor survives it.
"""
from __future__ import annotations

import json
import os
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from provider_backends.residency import pi as pi_mod
from provider_backends.residency import pi_native


_EXTENSION = Path(pi_native.__file__).with_name("pi_native.ts")

_WRAPPER = r'''#!/usr/bin/env python3
import os, sys
fd = int(os.environ["CCB_PI_CONTROL_FD"])
assert os.get_inheritable(fd), "the control descriptor did not reach the wrapper"
real = os.path.join(os.path.dirname(__file__), "real")
os.execvp(real, [real, *sys.argv[1:]])  # The wrapper resolves its CLI without a Pi positional argument.
'''

_NATIVE = r'''#!/usr/bin/env python3
import json, os, sys, threading, time
from pathlib import Path


def open_numbers():  # Before anything of the stand-in's own opens.
    found = []
    for number in range(3, 16):
        try:
            os.fstat(number)
        except OSError:
            continue
        found.append(number)
    return found


inherited = open_numbers()
ctl = Path(os.environ["PI_FAKE_CTL"])
argv = sys.argv[1:]
scenario = os.environ.get("PI_FAKE_SCENARIO", "text")
fd = int(os.environ.pop("CCB_PI_CONTROL_FD"))  # The extension's channel; a tool never sees it.
(ctl / "argv.json").write_text(json.dumps(argv))
(ctl / "console.json").write_text(json.dumps({
    "open": inherited, "ttys": [os.isatty(number) for number in (0, 1, 2)], "leader": os.getsid(0) == os.getpid(),
    "foreground": os.tcgetpgrp(0) == os.getpgrp(), "size": list(os.get_terminal_size()),
    "inheritable": os.get_inheritable(fd), "control": fd, "leaked": "CCB_PI_CONTROL_FD" in os.environ}))
if "--session" in argv:
    session_file = argv[argv.index("--session") + 1]
    with open(session_file, encoding="utf-8") as stream:
        session_id = json.loads(stream.readline())["id"]
else:
    session_id = os.environ.get("PI_FAKE_SESSION_ID", "fresh-session")
    session_file = str(Path(argv[argv.index("--session-dir") + 1]) / f"2026-01-01T00-00-00-000Z_{session_id}.jsonl")
Path(session_file).parent.mkdir(parents=True, exist_ok=True)
lock = threading.Lock()
state = {"isStreaming": False, "messages": 0, "activity": 0}
abort_event, run_done = threading.Event(), threading.Event()
run_done.set()
log = (ctl / "commands.jsonl").open("a", encoding="utf-8")


def out(obj):
    with lock:
        os.write(fd, (json.dumps(obj) + "\n").encode("utf-8"))


def respond(request_id, command, data=None, error=None):
    out({"id": request_id, "type": "response", "command": command, "success": error is None}
        | ({"data": data} if data is not None else {}) | ({"error": error} if error else {}))


def wait_for(name):
    end = time.monotonic() + 20
    while not (ctl / name).exists() and time.monotonic() < end:
        time.sleep(0.01)


def local_turn():  # What the user at the pane starts by pressing Enter: never a mailbox task.
    with lock:
        state["messages"], state["activity"] = state["messages"] + 1, state["activity"] + 1
    out({"type": "agent_start", "origin": "local"})
    out({"type": "agent_end", "origin": "local", "messages": []})


def run(body):
    prompt = {"role": "user", "content": [{"type": "text", "text": body}], "timestamp": 1}
    final = {"role": "assistant", "content": [{"type": "text", "text": f"pong:{body}"}], "stopReason": "stop",
             "timestamp": 1}
    start = {"type": "agent_start"}
    if not (ctl / "originless").exists():  # Every relayed agent event says whose turn it is.
        start["origin"] = "mailbox"
    out(start)
    if (ctl / "hang").exists():  # A turn that only an abort ends.
        abort_event.wait(20)
        final = {"role": "assistant", "content": [], "stopReason": "aborted"}
    else:
        if (ctl / "gated").exists():  # A turn the test ends, so a local turn can land inside it.
            wait_for("release")
        rows = [{"type": "session", "version": 3, "id": session_id, "timestamp": "2026-01-01T00:00:00.000Z",
                 "cwd": os.getcwd()},
                {"type": "model_change", "id": "e1", "parentId": None, "timestamp": "t", "provider": "p",
                 "modelId": "m"}]
        if os.path.exists(session_file):
            with open(session_file, encoding="utf-8") as stream:
                rows = [json.loads(line) for line in stream if line]
        for message in (prompt, final):
            rows.append({"type": "message", "id": f"e{len(rows)}", "parentId": rows[-1].get("id"),
                         "timestamp": "t", "message": message})
        with open(session_file, "w", encoding="utf-8") as stream:
            stream.write("".join(json.dumps(row) + "\n" for row in rows))  # Pi writes before agent_end.
        if (ctl / "settle_compacting").exists():  # Pi compacts right after the turn: the settled probe sees it.
            (ctl / "compacting").touch()
    with lock:
        state["isStreaming"] = False
        state["activity"] += 1
    out({"type": "agent_end", "origin": "mailbox", "messages": [prompt, final]})
    run_done.set()


def watch():  # The user at the pane, or a fault of Pi's, whenever the test says so.
    while True:
        for name, event in (("switch", "session_changed"), ("compaction", "compaction_start")):
            if (ctl / name).exists():
                os.unlink(ctl / name)
                out({"type": event, "origin": "local"})
        if (ctl / "quit").exists():
            os._exit(0)
        if (ctl / "local").exists():
            os.unlink(ctl / "local")
            local_turn()
        time.sleep(0.02)


threading.Thread(target=watch, daemon=True).start()
buffer = b""
while True:
    chunk = os.read(fd, 65536)
    if not chunk:
        break
    buffer += chunk
    *lines, buffer = buffer.split(b"\n")
    for line in lines:
        command = json.loads(line)
        log.write(json.dumps(command) + "\n")
        log.flush()
        kind = command["type"]
        if scenario == "mute":  # A child that never answers its control channel.
            continue
        draft, busy = (ctl / "draft").exists(), "dialog" if (ctl / "dialog").exists() else ""
        if kind == "get_state":
            with lock:
                streaming, messages, activity = state["isStreaming"], state["messages"], state["activity"]
            respond(command["id"], "get_state", {"sessionId": session_id, "sessionFile": session_file,
                                                  "isStreaming": streaming, "isCompacting": (ctl / "compacting").exists(),
                                                  "busy": busy,
                                                  "pendingMessageCount": 0, "messageCount": messages,
                                                  "activity": activity}
                    | ({} if (ctl / "malformed").exists() else {"editorBusy": draft}))
        elif kind == "prompt":
            if draft or busy or (ctl / "refuse_prompt").exists():  # The preflight refuses over a draft or a dialog.
                respond(command["id"], "prompt", error=busy or "draft_pending")
            else:
                run_done.clear()
                with lock:
                    state["isStreaming"], state["messages"] = True, state["messages"] + 1
                    state["activity"] += 1
                respond(command["id"], "prompt")  # Acceptance only; the turn reports itself in events.
                threading.Thread(target=run, args=(command["message"],), daemon=True).start()
        elif kind == "abort":
            abort_event.set()
            run_done.wait(20)
            respond(command["id"], "abort")
        elif kind == "shutdown":
            if draft or busy or (ctl / "refuse_close").exists():
                respond(command["id"], "shutdown", error=busy or "draft_pending")  # Refused: nothing shuts down.
            else:
                if scenario != "exit_on_close":  # The answer goes out first, or is lost in the exit.
                    respond(command["id"], "shutdown")
                run_done.wait(5)
                os._exit(0)
'''


class _Terminal:
    """What the driver may ask of the pane's relay; it closes the master as the real one does."""

    def __init__(self, ctl) -> None:
        self.ctl, self.calls, self.active, self.master = ctl, [], False, None
        self.answered_before_attach = None

    def attach(self, master_fd: int) -> None:
        self.answered_before_attach = (self.ctl / "commands.jsonl").exists()
        self.calls.append("attach")
        self.master, self.active = master_fd, True

    def detach(self) -> None:
        self.calls.append("detach")
        self.active = False
        if self.master is not None:
            os.close(self.master)
            self.master = None


def _until(predicate, timeout=15.0):
    end = time.monotonic() + timeout
    while not predicate():
        assert time.monotonic() < end, "condition not reached in time"
        time.sleep(0.02)


def _capture(function, *args, **kwargs):
    try:
        return function(*args, **kwargs)
    except Exception as exc:  # asserted on by the caller
        return exc


def _in_thread(results, function, *args, **kwargs):
    thread = threading.Thread(target=lambda: results.append(_capture(function, *args, **kwargs)))
    thread.start()
    return thread


@pytest.fixture
def worker(tmp_path):
    for name in ("bin", "home", "state", "cwd", "ctl"):
        (tmp_path / name).mkdir()
    real, wrapper = tmp_path / "bin" / "real", tmp_path / "bin" / "pi"
    for path, source in ((real, _NATIVE), (wrapper, _WRAPPER)):
        path.write_text(source.replace("#!/usr/bin/env python3", f"#!{sys.executable}", 1))
        path.chmod(0o755)
    ctl = tmp_path / "ctl"
    options = {"provider": "pi", "actor": "alpha", "cwd": str(tmp_path / "cwd"), "home": str(tmp_path / "home"),
               "state_dir": str(tmp_path / "state"), "argv": [str(wrapper), "--offline"], "env": {}}

    def commands(kind):
        path = ctl / "commands.jsonl"
        rows = [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []
        return [row["type"] for row in rows if row["type"] == kind]

    return SimpleNamespace(
        options=options, ctl=ctl, commands=commands, sessions=tmp_path / "state" / "sessions",
        make=lambda terminal=None, scenario="text": pi_native.NativeDriver(options | {
            "env": {"PI_FAKE_CTL": str(ctl), "PI_FAKE_SCENARIO": scenario}},
            terminal if terminal is not None else _Terminal(ctl)),
    )


def test_native_child_is_a_terminal_session_leader_reached_through_the_wrapper(worker, monkeypatch):
    monkeypatch.setattr(pi_native.shutil, "get_terminal_size", lambda: os.terminal_size((97, 13)))
    terminal = _Terminal(worker.ctl)
    driver = worker.make(terminal)
    driver.open()
    console = json.loads((worker.ctl / "console.json").read_text())
    assert console == dict(open=[3], ttys=[True, True, True], leader=True, foreground=True, size=[97, 13],
                           inheritable=True, control=3, leaked=False)  # the original is closed: only the slot is open
    argv = json.loads((worker.ctl / "argv.json").read_text())
    assert argv == ["--offline", "--session-dir", str(worker.sessions), "--extension", str(_EXTENSION)]
    assert terminal.calls == ["attach"] and terminal.active and terminal.answered_before_attach is False
    probe = driver.probe()
    assert (probe["idle"], probe["reason"], probe["interactive"], probe["editor_busy"]) == (True, "idle", True, False)
    assert probe["activity"] == 0
    assert driver.run("hello", delivery_id="d1", reply=True) == "pong:hello"
    assert driver.probe()["activity"] == 2  # once when the turn began, once when it ended; never per poll
    assert driver.probe()["activity"] == 2
    held = dict(driver.checkpoint(), session_id="fresh-session")
    child, master, control = driver._proc.pid, terminal.master, driver._control.fileno()
    driver.close()
    assert driver._proc is None and driver._control is None and terminal.active is False
    assert terminal.calls == ["attach", "detach"]
    for descriptor in (master, control):  # Nothing of the child's stays open.
        with pytest.raises(OSError):
            os.fstat(descriptor)
    resumed = worker.make(_Terminal(worker.ctl))
    resumed.open(held)
    assert json.loads((worker.ctl / "argv.json").read_text()) == [
        "--offline", "--session-dir", str(worker.sessions), "--session", held["session_path"],
        "--extension", str(_EXTENSION)]
    probe = resumed.probe()
    assert probe["pid"] != child and (probe["session_id"], probe["revision"]) == ("fresh-session", held["revision"])
    assert resumed.run("second", delivery_id="d2", reply=True) == "pong:second"
    resumed.close()


def test_native_close_refused_keeps_the_child_its_terminal_and_the_driver_serving(worker):
    terminal = _Terminal(worker.ctl)
    driver = worker.make(terminal)
    driver.open()
    child = driver._proc
    (worker.ctl / "refuse_close").touch()
    with pytest.raises(RuntimeError, match="shutdown_refused"):
        driver.close()
    assert child.poll() is None and driver._proc is child and driver._closing is False
    assert terminal.active and terminal.calls == ["attach"]
    assert driver.run("still served", delivery_id="d1", reply=True) == "pong:still served"
    (worker.ctl / "refuse_close").unlink()
    driver.close()
    assert child.returncode == 0 and driver._proc is None and terminal.calls == ["attach", "detach"]
    assert worker.commands("shutdown") == ["shutdown", "shutdown"]


@pytest.mark.parametrize("scenario", ["text", "exit_on_close"])
def test_native_close_confirms_the_exit_whether_or_not_the_answer_was_read(worker, scenario):
    driver = worker.make(scenario=scenario)
    driver.open()
    child = driver._proc
    driver.close()
    assert child.returncode == 0 and driver._proc is None and driver._control is None


def test_native_open_fails_closed_when_nothing_answers_the_control_descriptor(worker, monkeypatch):
    monkeypatch.setattr(pi_mod, "_START_BUDGET", 0.5)
    monkeypatch.setattr(pi_mod, "_CLOSE_BUDGET", 0.5)
    terminal = _Terminal(worker.ctl)
    driver = worker.make(terminal, scenario="mute")
    with pytest.raises(RuntimeError, match="failed open"):
        driver.open()
    assert driver._proc.poll() is None  # close never signals: the supervisor abandons it
    driver.destroy()
    assert driver._proc is None and driver._control is None and terminal.calls == ["attach", "detach"]


def test_native_draft_blocks_the_prompt_and_the_shutdown_but_not_the_probe(worker):
    terminal = _Terminal(worker.ctl)
    driver = worker.make(terminal)
    driver.open()
    (worker.ctl / "draft").touch()
    probe = driver.probe()
    assert (probe["idle"], probe["editor_busy"]) == (True, True)
    with pytest.raises(pi_mod.PiTaskError) as caught:
        driver.run("x", delivery_id="d1", reply=True)
    assert (caught.value.reason, caught.value.detail) == ("rejected", "draft_pending")
    with pytest.raises(RuntimeError, match="shutdown_refused"):
        driver.close()
    assert driver._proc.poll() is None and terminal.active and worker.commands("prompt") == ["prompt"]
    (worker.ctl / "draft").unlink()
    assert driver.probe()["editor_busy"] is False
    driver.close()
    assert driver._proc is None and terminal.active is False


def test_native_local_turn_is_never_a_mailbox_result(worker):
    driver = worker.make()
    driver.open()
    (worker.ctl / "local").touch()
    _until(lambda: driver.probe()["activity"] == 1)
    assert driver.probe()["idle"] is True
    assert driver.run("mailbox", delivery_id="d1", reply=True) == "pong:mailbox"
    driver.close()


def test_native_cancel_aborts_the_mailbox_turn_only(worker):
    driver = worker.make()
    driver.open()
    (worker.ctl / "hang").touch()
    results = []
    thread = _in_thread(results, driver.run, "slow", delivery_id="d1", reply=True)
    _until(lambda: driver.probe()["reason"] == "streaming")
    driver.cancel()
    thread.join(15)
    assert not thread.is_alive() and isinstance(results[0], pi_mod.PiTaskError)
    assert results[0].reason == "cancelled"
    (worker.ctl / "hang").unlink()
    _until(lambda: driver.probe()["idle"])
    driver.close()


def test_native_user_exit_leaves_the_bound_session_provable_from_disk(worker):
    driver = worker.make()
    driver.open()
    driver.run("first", delivery_id="d1", reply=True)
    held = dict(driver.checkpoint(), session_id="fresh-session")
    (worker.ctl / "quit").touch()
    _until(lambda: driver._proc.poll() is not None)
    _until(lambda: driver._fault is not None)
    with pytest.raises(pi_mod.PiProtocolError, match="control closed"):
        driver.probe()
    driver.close()
    assert driver._proc is None
    assert driver.final() == {key: held[key] for key in ("session_path", "leaf_id", "revision")}


def test_native_final_of_an_unwritten_session_is_none_and_of_a_broken_history_refuses(worker):
    driver = worker.make()
    driver.open()
    driver.close()
    assert driver.final() is None
    driver = worker.make()
    driver.open()
    driver.run("first", delivery_id="d1", reply=True)
    held = dict(driver.checkpoint(), session_id="fresh-session")
    driver.close()
    assert driver.final() == {key: held[key] for key in ("session_path", "leaf_id", "revision")}
    path = Path(held["session_path"])
    path.write_bytes(path.read_bytes()[:-1])
    with pytest.raises(ValueError, match="pi_history_partial"):
        driver.final()


def test_native_local_turn_inside_a_mailbox_task_never_settles_it(worker):
    driver = worker.make()
    driver.open()
    (worker.ctl / "gated").touch()
    results = []
    thread = _in_thread(results, driver.run, "slow", delivery_id="d1", reply=True)
    _until(lambda: driver.probe()["reason"] == "streaming")
    (worker.ctl / "local").touch()
    _until(lambda: driver.probe()["activity"] == 2)
    time.sleep(0.3)  # The local agent_end reached the driver long ago.
    assert thread.is_alive() and results == []
    (worker.ctl / "release").touch()
    thread.join(15)
    assert results == ["pong:slow"]
    driver.close()


def test_native_relayed_faults_fail_closed(worker):
    driver = worker.make()
    driver.open()
    (worker.ctl / "compaction").touch()
    _until(lambda: not (worker.ctl / "compaction").exists())
    assert driver.probe()["idle"] is True  # Compaction is what Pi's state reports, never an unfinished relay
    (worker.ctl / "originless").touch()
    with pytest.raises(pi_mod.PiProtocolError, match="no origin"):
        driver.run("x", delivery_id="d1", reply=True)
    with pytest.raises(pi_mod.PiProtocolError):
        driver.probe()  # every waiter fails at once
    (worker.ctl / "quit").touch()
    driver.close()
    assert driver._proc is None


def test_native_session_change_is_a_fault_at_once(worker):
    driver = worker.make()
    driver.open()
    (worker.ctl / "switch").touch()
    _until(lambda: driver._fault is not None)
    with pytest.raises(pi_mod.PiProtocolError, match="switched"):
        driver.probe()
    (worker.ctl / "quit").touch()
    driver.close()
    assert driver._proc is None


def test_native_dialog_is_not_idle_and_refuses_a_prompt_and_a_shutdown(worker):
    terminal = _Terminal(worker.ctl)
    driver = worker.make(terminal)
    driver.open()
    (worker.ctl / "dialog").touch()
    probe = driver.probe()
    assert (probe["idle"], probe["reason"], probe["editor_busy"]) == (False, "dialog", False)
    with pytest.raises(pi_mod.PiTaskError) as caught:
        driver.run("x", delivery_id="d1", reply=True)
    assert (caught.value.reason, caught.value.detail) == ("rejected", "dialog")
    with pytest.raises(RuntimeError, match="shutdown_refused"):
        driver.close()
    assert driver._proc.poll() is None and terminal.active and worker.commands("prompt") == ["prompt"]
    (worker.ctl / "dialog").unlink()
    assert driver.probe()["idle"] is True
    driver.close()
    assert driver._proc is None and terminal.active is False


def test_native_state_without_the_native_fields_is_a_fault(worker):
    driver = worker.make()
    driver.open()
    (worker.ctl / "malformed").touch()
    with pytest.raises(pi_mod.PiProtocolError, match="native state"):
        driver.probe()
    driver.close()  # raised in the caller, so the child itself is still a cooperative one
    assert driver._proc is None


def test_native_compaction_seen_at_settlement_does_not_latch(worker):
    driver = worker.make()
    driver.open()
    (worker.ctl / "settle_compacting").touch()
    assert driver.run("first", delivery_id="d1", reply=True) == "pong:first"
    assert driver.probe()["reason"] == "compacting"
    (worker.ctl / "compacting").unlink()
    assert driver.probe()["idle"] is True  # What Pi reports now, never a latch left by the settled turn
    assert driver.checkpoint()["revision"] == driver.probe()["revision"]
    (worker.ctl / "settle_compacting").unlink()
    assert driver.run("second", delivery_id="d2", reply=True) == "pong:second"
    driver.close()
    assert driver._proc is None


def test_native_validates_like_the_base_driver_and_needs_a_terminal(worker):
    assert pi_native.validate is pi_mod.validate
    with pytest.raises(ValueError, match="terminal"):
        worker.make(terminal=object())
    with pytest.raises(ValueError):
        pi_native.NativeDriver(worker.options | {"argv": [str(worker.ctl / "pi"), "--mode", "rpc"]},
                               _Terminal(worker.ctl))
