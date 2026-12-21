"""Resident Pi worker against a scripted ``pi --mode rpc`` stand-in.

The stand-in speaks Pi's JSON-lines protocol on stdio and keeps the observable
habits the driver depends on: the session file appears with the first
assistant message, a prompt response only acknowledges acceptance, one prompt
may run several ``agent_start`` .. ``agent_end`` cycles, and stdin EOF ends
the process.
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


_FAKE = r'''#!/usr/bin/env python3
import json, os, sys, threading, time
from pathlib import Path

ctl = Path(os.environ["PI_FAKE_CTL"])
argv = sys.argv[1:]
scenario = os.environ.get("PI_FAKE_SCENARIO", "text")
(ctl / "argv.json").write_text(json.dumps(argv))
if scenario == "spawn":  # A tool subprocess sharing the worker's process group.
    import subprocess
    tool = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"],
                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    (ctl / "child.pid").write_text(str(tool.pid))
log = (ctl / "commands.jsonl").open("a", encoding="utf-8")
lock = threading.Lock()
state = {"isStreaming": False, "isCompacting": False, "messages": 0}
abort_event, run_done, dialog_event = threading.Event(), threading.Event(), threading.Event()
if "--session" in argv:
    session_file = argv[argv.index("--session") + 1]
    with open(session_file, encoding="utf-8") as stream:
        session_id = json.loads(stream.readline())["id"]
else:
    session_id = os.environ.get("PI_FAKE_SESSION_ID", "fresh-session")
    session_file = str(Path(argv[argv.index("--session-dir") + 1]) / f"2026-01-01T00-00-00-000Z_{session_id}.jsonl")
Path(session_file).parent.mkdir(parents=True, exist_ok=True)  # Pi creates its session dir itself.


def out(obj):
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()


def respond(request_id, command, data=None, error=None):
    response = {"id": request_id, "type": "response", "command": command, "success": error is None}
    out(response | ({"data": data} if data is not None else {}) | ({"error": error} if error else {}))


def entries():
    if not os.path.exists(session_file):
        return [{"type": "session", "version": 3, "id": session_id, "timestamp": "2026-01-01T00:00:00.000Z",
                 "cwd": os.getcwd()},
                {"type": "model_change", "id": "e1", "parentId": None, "timestamp": "t", "provider": "p", "modelId": "m"},
                {"type": "thinking_level_change", "id": "e2", "parentId": "e1", "timestamp": "t", "thinkingLevel": "off"}]
    with open(session_file, encoding="utf-8") as stream:
        return [json.loads(line) for line in stream if line]


def persist(messages):
    """Pi writes the file only once an assistant message exists."""
    if not any(message["role"] == "assistant" for message in messages):
        return
    with lock:
        rows = entries()
        for message in messages:
            rows.append({"type": "message", "id": f"e{len(rows)}", "parentId": rows[-1].get("id"),
                         "timestamp": "t", "message": message})
        with open(session_file, "w", encoding="utf-8") as stream:
            stream.write("".join(json.dumps(row) + "\n" for row in rows))


def get_state():
    with lock:
        streaming, compacting, messages = state["isStreaming"], state["isCompacting"], state["messages"]
    session = "other-session" if (ctl / "switch").exists() else session_id
    return {"model": {"id": "echo"}, "thinkingLevel": "medium", "isStreaming": streaming, "isCompacting": compacting,
            "steeringMode": "all", "followUpMode": "one-at-a-time", "sessionFile": session_file, "sessionId": session,
            "autoCompactionEnabled": True, "messageCount": messages, "pendingMessageCount": 0}


def assistant(content, stop_reason, **extra):
    return {"role": "assistant", "content": content, "api": "openai-completions", "provider": "loopback",
            "model": "echo", "stopReason": stop_reason, "timestamp": 1} | extra


def text(value):
    return {"type": "text", "text": value}


def streaming(value):
    with lock:
        state["isStreaming"] = value


def wait_for(path):
    end = time.monotonic() + 20
    while not Path(path).exists() and time.monotonic() < end:
        time.sleep(0.01)


def ended(messages):
    out({"type": "agent_end", "messages": messages})


def run(body):
    streaming(True)
    with lock:
        state["messages"] += 1  # The prompt enters the agent context when a run begins.
    prompt = {"role": "user", "content": [text(body)], "timestamp": 1}
    failure = assistant([], "error", errorMessage="overloaded")
    final = None
    if scenario in ("hang", "hang_late") and body.startswith("slow"):
        out({"type": "agent_start"})
        abort_event.wait(20)
        streaming(False)
        ended([assistant([], "aborted")])
    elif scenario in ("error", "retry", "retry_fail"):
        streaming(False)
        out({"type": "agent_start"})
        if scenario == "error":
            final = assistant([], "error", errorMessage="provider down")
        else:
            out({"type": "message_end", "message": failure})
            ended([failure])  # The failed attempt; Pi then retries with backoff.
            out({"type": "auto_retry_start", "attempt": 1, "maxAttempts": 3, "delayMs": 2000, "errorMessage": "overloaded"})
            if scenario == "retry_fail":
                out({"type": "auto_retry_end", "success": False, "attempt": 1, "finalError": "overloaded"})
            else:
                wait_for(ctl / "release")
                streaming(True)
                final = assistant([text("pong:retry")], "stop")
                out({"type": "agent_start"})
    elif scenario == "mute":  # Stdout ends while the child lives on: nothing is ever answered again.
        out({"type": "agent_start"})
        devnull = os.open(os.devnull, os.O_WRONLY)
        os.dup2(devnull, sys.stdout.fileno())  # The pipe's write end closes; later answers vanish instead of raising.
        os.close(devnull)
        run_done.wait(20)
        return
    else:
        out({"type": "agent_start"})
        if scenario == "tool":
            call = {"type": "toolCall", "id": "call_1", "name": "bash", "arguments": {"command": "echo hi"}}
            out({"type": "message_end", "message": assistant([call], "toolUse")})
            out({"type": "tool_execution_start", "toolCallId": "call_1", "toolName": "bash", "args": call["arguments"]})
            streaming(False)
            wait_for(ctl / "release")
            out({"type": "tool_execution_end", "toolCallId": "call_1", "toolName": "bash", "result": {"content": []},
                 "isError": False})
            final = assistant([text("pong:tool")], "stop")
        elif scenario == "dialog":
            out({"type": "extension_ui_request", "id": "d1", "method": "confirm", "title": "Allow bash?", "message": "echo hi"})
            dialog_event.wait(20)
            final = assistant([text("denied")], "stop")
        else:
            out({"type": "message_end", "message": prompt})
            final = assistant([text(f"pong:{body}")], "stop")
    if final is None:
        run_done.set()
        return
    # Pi writes every message before agent_end reaches the client.
    out({"type": "message_end", "message": final})
    if scenario == "retry":
        out({"type": "auto_retry_end", "success": True, "attempt": 1})
    persist([prompt, final])
    streaming(False)
    ended([final])
    run_done.set()


def guarded(body):
    try:
        run(body)
    except Exception as exc:  # Never leave the driver waiting on a broken stand-in.
        streaming(False)
        ended([assistant([text(str(exc))], "error", errorMessage=f"stand-in failed: {exc}")])
        run_done.set()


while True:
    line = sys.stdin.readline()
    if not line:
        break
    command = json.loads(line)
    if scenario == "exit_early":  # Gone before its first answer.
        os._exit(3)
    log.write(json.dumps(command) + "\n")
    log.flush()
    kind = command["type"]
    if kind == "get_state":
        respond(command["id"], "get_state", get_state())
    elif kind == "prompt":
        if scenario == "reject":
            respond(command["id"], "prompt", error="no model selected")
        else:
            respond(command["id"], "prompt")
            if scenario == "garbage":
                sys.stdout.write("not json\n")
                sys.stdout.flush()
            elif scenario == "exit":
                os._exit(3)
            elif scenario != "handled":
                threading.Thread(target=guarded, args=(command["message"],), daemon=True).start()
    elif kind == "abort":
        abort_event.set()
        if scenario != "hang_late":
            run_done.wait(20)
        respond(command["id"], "abort")
    elif kind == "extension_ui_response":
        (ctl / "dialog_response").write_text(json.dumps(command))
        dialog_event.set()
if scenario == "stubborn":
    while True:
        time.sleep(1)
'''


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
    pi = tmp_path / "bin" / "pi"
    pi.write_text(_FAKE.replace("#!/usr/bin/env python3", f"#!{sys.executable}", 1))
    pi.chmod(0o755)
    options = {"provider": "pi", "actor": "alpha", "cwd": str(tmp_path / "cwd"), "home": str(tmp_path / "home"),
               "state_dir": str(tmp_path / "state"), "argv": [str(pi), "--offline"], "env": {}}
    ctl = tmp_path / "ctl"

    def commands(kind):
        path = ctl / "commands.jsonl"
        return [json.loads(line)["type"] for line in path.read_text().splitlines() if json.loads(line)["type"] == kind]

    return SimpleNamespace(
        options=options, ctl=ctl, commands=commands, sessions=tmp_path / "state" / "sessions",
        make=lambda scenario="text", **changes: pi_mod.Driver(options | {
            "env": {"PI_FAKE_CTL": str(ctl), "PI_FAKE_SCENARIO": scenario}} | changes),
        release=lambda: (ctl / "release").touch(),
    )


@pytest.mark.parametrize("argv", [
    ["pi"], ["pi", "--offline"], ["pi", "--provider", "openai", "--model", "-p"], ["pi", "-nt", "-e", "/x/y.ts"],
])
def test_validate_keeps_mode_session_and_lifetime_to_the_worker(argv):
    pi_mod.validate(argv)


@pytest.mark.parametrize("argv", [
    [], "pi", ["pi", ""], ["pi", "--mode", "rpc"], ["pi", "-p"], ["pi", "--print"], ["pi", "-c"], ["pi", "--continue"],
    ["pi", "-r"], ["pi", "--resume"], ["pi", "--session", "/s/x.jsonl"], ["pi", "--session-dir", "/s"],
    ["pi", "--help"], ["pi", "-v"], ["pi", "hello"], ["pi", "@file.txt"], ["pi", "--"], ["pi", "--plan"],
    ["pi", "--model=x"], ["pi", "-x"], ["pi", "--model"], ["pi", "--no-approve"],
])
def test_validate_rejects_anything_that_steers_the_cli(argv):
    with pytest.raises(ValueError):
        pi_mod.validate(argv)


@pytest.mark.parametrize("change", [
    {"provider": "omp"}, {"actor": ""}, {"cwd": "relative"}, {"home": "/nonexistent/home"}, {"state_dir": None},
    {"argv": ["pi", "-c"]}, {"argv": ["/nonexistent/pi"]}, {"env": {"HOME": "/elsewhere"}},
    {"env": {"PI_CODING_AGENT_DIR": "/elsewhere"}}, {"env": {"PI_CODING_AGENT_SESSION_DIR": "/elsewhere"}},
    {"env": {"PATH": None}}, {"extra": True},
])
def test_driver_refuses_untrusted_options(worker, change):
    with pytest.raises(ValueError):
        pi_mod.Driver(worker.options | change)


def test_fresh_worker_is_idle_but_only_durable_once_pi_wrote_history(worker):
    driver = worker.make()
    driver.open()
    idle = driver.probe()
    assert idle["idle"] is True and idle["reason"] == "idle" and idle["session_id"] == "fresh-session"
    assert idle["revision"] and idle["leaf_id"] == "" and idle["pid"] > 0
    assert not os.path.exists(idle["session_path"])
    with pytest.raises(ValueError, match="pi_session_not_durable"):
        driver.checkpoint()
    assert driver.run("hello", delivery_id="d1", reply=True) == "pong:hello"
    probe = driver.probe()
    assert probe["idle"] and probe["leaf_id"] == "e4" and probe["revision"] != idle["revision"]
    assert driver.checkpoint() == {"session_path": probe["session_path"], "leaf_id": "e4",
                                   "revision": probe["revision"]}
    driver.close()
    assert driver._proc is None
    with pytest.raises(ProcessLookupError):
        driver.probe()


def test_a_fresh_worker_never_adopts_an_existing_session(worker):
    existing = worker.sessions / "2026-01-01T00-00-00-000Z_fresh-session.jsonl"
    existing.parent.mkdir(parents=True)
    existing.write_text(json.dumps({"type": "session", "version": 3, "id": "fresh-session", "cwd": "/x"}) + "\n")
    driver = worker.make()
    with pytest.raises(pi_mod.PiProtocolError, match="existing session"):
        driver.open()
    assert driver._proc is None


def test_close_is_cooperative_and_wake_opens_the_exact_session(worker):
    driver = worker.make()
    driver.open()
    driver.run("first", delivery_id="d1", reply=True)
    checkpoint = dict(driver.checkpoint(), session_id="fresh-session")
    first_pid = driver._proc.pid
    driver.close()
    resumed = worker.make()
    resumed.open(checkpoint | {"generation": 7})  # The supervisor's own keys ride along.
    assert json.loads((worker.ctl / "argv.json").read_text())[-2:] == ["--session", checkpoint["session_path"]]
    probe = resumed.probe()
    assert probe["idle"] and probe["pid"] != first_pid
    assert (probe["session_id"], probe["revision"]) == ("fresh-session", checkpoint["revision"])
    assert resumed.run("second", delivery_id="d2", reply=True) == "pong:second"
    assert resumed.probe()["revision"] != checkpoint["revision"]
    resumed.close()


@pytest.mark.parametrize("damage, reason", [
    ("append", "pi_revision_mismatch"), ("remove", "pi_session_file_missing"),
    ("cwd", "pi_session_work_dir_mismatch"), ("outside", "outside the worker's session dir"),
    ("no_revision", "pi checkpoint revision is required"),
])
def test_wake_refuses_a_session_it_cannot_confirm(worker, damage, reason):
    driver = worker.make()
    driver.open()
    driver.run("first", delivery_id="d1", reply=True)
    checkpoint = dict(driver.checkpoint(), session_id="fresh-session")
    driver.close()
    path = Path(checkpoint["session_path"])
    if damage == "append":
        with open(path, "a", encoding="utf-8") as stream:
            stream.write(json.dumps({"type": "message", "id": "e5", "parentId": "e4",
                                     "message": {"role": "user", "content": "more"}}) + "\n")
    elif damage == "remove":
        os.unlink(path)
    elif damage == "cwd":
        rows = path.read_text().splitlines()
        path.write_text("\n".join([json.dumps(json.loads(rows[0]) | {"cwd": "/somewhere/else"}), *rows[1:]]) + "\n")
    elif damage == "outside":
        checkpoint["session_path"] = str(worker.ctl.parent / "elsewhere.jsonl")
    else:
        checkpoint.pop("revision")
    resumed = worker.make()
    with pytest.raises(ValueError, match=reason):
        resumed.open(checkpoint)
    assert resumed._proc is None


@pytest.mark.parametrize("reply", [False, True])
def test_run_waits_for_native_completion_whatever_the_reply_flag(worker, reply):
    driver = worker.make("hang")
    driver.open()
    results = []
    thread = _in_thread(results, driver.run, "slow", delivery_id="d1", reply=reply)
    _until(lambda: driver.probe()["reason"] == "streaming")
    assert thread.is_alive() and results == []  # Accepted by Pi, not completed.
    driver.cancel()
    thread.join(15)
    assert isinstance(results[0], pi_mod.PiTaskError) and results[0].reason == "cancelled"
    _until(lambda: driver.probe()["idle"])
    assert worker.commands("abort") == ["abort"]
    driver.close()


def test_close_refuses_a_busy_worker_without_aborting_it(worker):
    driver = worker.make("hang")
    driver.open()
    results = []
    thread = _in_thread(results, driver.run, "slow", delivery_id="d1", reply=False)
    _until(lambda: driver.probe()["reason"] == "streaming")
    with pytest.raises(RuntimeError, match="busy"):
        driver.close()
    assert worker.commands("abort") == [] and driver._proc.poll() is None and thread.is_alive()
    driver.cancel()
    thread.join(15)
    driver.close()
    assert driver._proc is None


def test_cancel_aborts_the_current_task_only_and_never_reaches_the_next(worker):
    driver = worker.make("hang")
    driver.open()
    results = []
    thread = _in_thread(results, driver.run, "slow", delivery_id="d1", reply=True)
    _until(lambda: driver.probe()["reason"] == "streaming")
    driver.cancel()
    thread.join(15)
    assert not thread.is_alive() and isinstance(results[0], pi_mod.PiTaskError)
    assert results[0].reason == "cancelled"
    driver.cancel()
    assert worker.commands("abort") == ["abort"]
    assert driver.run("next", delivery_id="d2", reply=True) == "pong:next"
    assert worker.commands("abort") == ["abort"]
    driver.close()


def test_agent_end_after_the_abort_response_still_settles_the_cancelled_task(worker):
    driver = worker.make("hang_late")
    driver.open()
    results = []
    thread = _in_thread(results, driver.run, "slow", delivery_id="d1", reply=True)
    _until(lambda: driver.probe()["reason"] == "streaming")
    driver.cancel()
    thread.join(15)
    assert not thread.is_alive() and isinstance(results[0], pi_mod.PiTaskError)
    assert results[0].reason == "cancelled"
    _until(lambda: driver.probe()["idle"])
    driver.close()


@pytest.mark.parametrize("scenario, reason, detail", [
    ("error", "error", "provider down"), ("reject", "rejected", "no model selected"),
    ("retry_fail", "error", "overloaded"),
])
def test_run_raises_instead_of_returning_a_failed_turn(worker, scenario, reason, detail):
    driver = worker.make(scenario)
    driver.open()
    with pytest.raises(pi_mod.PiTaskError) as caught:
        driver.run("x", delivery_id="d1", reply=True)
    assert (caught.value.reason, caught.value.detail) == (reason, detail)
    assert driver.probe()["idle"]
    driver.close()


def test_run_waits_through_an_auto_retry_cycle(worker):
    driver = worker.make("retry")
    driver.open()
    results = []
    thread = _in_thread(results, driver.run, "x", delivery_id="d1", reply=True)
    _until(lambda: driver.probe()["reason"] == "auto_retry")
    assert thread.is_alive() and results == []
    worker.release()
    thread.join(15)
    assert results == ["pong:retry"] and driver.probe()["idle"]
    driver.close()


def test_an_outstanding_tool_blocks_idle_until_it_ends(worker):
    driver = worker.make("tool")
    driver.open()
    results = []
    thread = _in_thread(results, driver.run, "x", delivery_id="d1", reply=True)
    _until(lambda: driver.probe()["reason"] == "tool_running")
    assert driver.probe()["idle"] is False
    worker.release()
    thread.join(15)
    assert results == ["pong:tool"] and driver.probe()["idle"]
    driver.close()


def test_extension_dialog_is_refused_at_once_instead_of_left_pending(worker):
    driver = worker.make("dialog")
    driver.open()
    assert driver.run("x", delivery_id="d1", reply=True) == "denied"
    assert json.loads((worker.ctl / "dialog_response").read_text()) == {
        "type": "extension_ui_response", "id": "d1", "cancelled": True}
    assert driver.probe()["idle"]
    driver.close()


@pytest.mark.parametrize("reply", [False, True])
def test_prompt_accepted_without_an_agent_run_is_rejected(worker, reply):
    driver = worker.make("handled")
    driver.open()
    with pytest.raises(pi_mod.PiTaskError) as caught:
        driver.run("/command", delivery_id="d1", reply=reply)
    assert caught.value.reason == "no_agent_turn"
    assert driver.probe()["idle"]
    driver.close()


def test_close_reports_a_child_that_ignores_eof_and_never_signals_it(worker, monkeypatch):
    monkeypatch.setattr(pi_mod, "_CLOSE_BUDGET", 0.5)
    driver = worker.make("stubborn")
    driver.open()
    child = driver._proc
    with pytest.raises(TimeoutError, match="stdin EOF"):
        driver.close()
    assert child.poll() is None and driver._proc is child
    driver.destroy()
    assert child.poll() is not None and driver._proc is None


def _alive(pid):
    try:
        return pi_mod._process(pid)[0] not in (b"Z", b"X")
    except FileNotFoundError:
        return False

def test_emergency_destroy_ends_only_the_verified_process_group(worker):
    driver = worker.make("spawn")
    driver.open()
    leader = driver._proc
    tool = int((worker.ctl / "child.pid").read_text())
    assert os.getpgid(leader.pid) == leader.pid and os.getpgid(tool) == leader.pid
    driver._born = 0  # No longer provably the child this driver started.
    with pytest.raises(ProcessLookupError):
        driver.destroy()
    assert leader.poll() is None and _alive(tool)
    driver._born = pi_mod._process(leader.pid)[3]
    driver.destroy()
    assert leader.poll() is not None and driver._proc is None
    _until(lambda: not _alive(tool))


@pytest.mark.parametrize("scenario", ["garbage", "exit"])
def test_a_broken_protocol_fails_closed(worker, scenario):
    driver = worker.make(scenario)
    driver.open()
    with pytest.raises(pi_mod.PiProtocolError):
        driver.run("x", delivery_id="d1", reply=True)
    with pytest.raises(pi_mod.PiProtocolError):
        driver.probe()
    driver.close()
    assert driver._proc is None


def test_a_child_that_ends_stdout_before_its_first_answer_fails_open_at_once(worker, monkeypatch):
    monkeypatch.setattr(pi_mod, "_START_BUDGET", 30.0)  # A slow start is still waited for; a lost one is not.
    driver = worker.make("exit_early")
    started = time.monotonic()
    with pytest.raises(pi_mod.PiProtocolError, match="stdout closed"):
        driver.open()
    assert time.monotonic() - started < 10 and driver._proc is None


def test_stdout_ending_mid_task_fails_the_task_and_every_waiter_while_the_child_lives(worker):
    driver = worker.make("mute")
    driver.open()
    results = []
    thread = _in_thread(results, driver.run, "x", delivery_id="d1", reply=True)
    thread.join(15)
    assert not thread.is_alive() and isinstance(results[0], pi_mod.PiProtocolError)
    assert "stdout closed" in str(results[0])
    with pytest.raises(pi_mod.PiProtocolError, match="stdout closed"):
        driver.probe()
    assert driver._proc.poll() is None  # Nothing was signalled: the child itself is still running.
    driver.close()  # Nothing is in flight any more, so the cooperative close is allowed.
    assert driver._proc is None


def test_a_stale_reader_ending_after_a_new_child_opened_faults_nothing(worker):
    driver = worker.make()
    driver.open()
    driver.close()
    ended = threading.Event()

    def lost_stdout():  # What the reader of a child this driver no longer owns is still waiting on.
        ended.wait(15)
        return
        yield

    reader = threading.Thread(target=driver._read_stdout, args=(SimpleNamespace(stdout=lost_stdout()),), daemon=True)
    reader.start()
    driver.open()  # A new child owns the driver; the old reader's end must not fault it.
    ended.set()
    reader.join(15)
    assert not reader.is_alive() and driver.run("hello", delivery_id="d1", reply=True) == "pong:hello"
    driver.close()


def test_a_switched_session_is_never_reported_as_the_opened_one(worker):
    driver = worker.make()
    driver.open()
    (worker.ctl / "switch").touch()
    with pytest.raises(pi_mod.PiProtocolError, match="switched"):
        driver.probe()
    driver.close()


def test_revision_covers_history_but_not_lifecycle_markers(tmp_path):
    sid = "0195acde-0000-7000-8000-000000000000"
    path = tmp_path / f"x_{sid}.jsonl"
    header = {"type": "session", "version": 3, "id": sid, "cwd": str(tmp_path)}
    rows = [header, {"type": "message", "id": "a", "parentId": None, "message": {"role": "user"}},
            {"type": "custom", "id": "b", "parentId": "a", "customType": "session_exit", "data": {"t": 1}}]

    def write(*entries):
        path.write_text("".join(json.dumps(row) + "\n" for row in entries))

    write(*rows)
    first = pi_mod._history(str(path), sid)
    write(*rows[:2], {"type": "custom", "id": "c", "parentId": "a", "customType": "session_activation"})
    assert pi_mod._history(str(path), sid) == first
    write(*rows, {"type": "message", "id": "d", "parentId": "b", "message": {"role": "assistant"}})
    grown = pi_mod._history(str(path), sid)
    assert grown[0] != first[0] and grown[1] == "d"
    write(*rows, {"type": "message", "id": "e", "parentId": "missing"})
    with pytest.raises(ValueError, match="pi_history_malformed"):
        pi_mod._history(str(path), sid)
    with pytest.raises(ValueError, match="pi_session_header_mismatch"):
        pi_mod._history(str(path), "other")
    path.write_bytes(path.read_bytes()[:-1])
    with pytest.raises(ValueError, match="pi_history_partial"):
        pi_mod._history(str(path), sid)
