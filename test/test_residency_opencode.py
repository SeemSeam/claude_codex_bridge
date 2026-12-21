"""Resident OpenCode driver against a deterministic ACP fake.

The fake speaks the subset of OpenCode's ACP mode the driver relies on:
``initialize``, ``session/new``, ``session/list``, ``session/load`` (with the
replay shape OpenCode uses), ``session/prompt`` with streamed notifications,
``session/request_permission`` and ``session/cancel``. Sessions persist in the
work directory so a second driver process can resume one.
"""
from __future__ import annotations

import json
import os
import stat
import sys
import threading
import time
from types import SimpleNamespace

import pytest

from provider_backends.residency import opencode

_PINNED = {"agent": {"build": {"permission": {"*": "ask", "read": "allow", "glob": "allow", "grep": "allow", "list": "allow", "todowrite": "allow"}}}}
_FULL = {"bash": "ask", "edit": "ask", "webfetch": "ask", "websearch": "ask", "external_directory": "ask", "doom_loop": "ask", "task": "ask", "question": "ask"}

_FAKE = r'''
import json, os, secrets, signal, subprocess, sys, threading, time
root = sys.argv[sys.argv.index("--cwd") + 1]
modes = set(os.environ.get("FAKE_MODE", "").split(","))
out = threading.Lock()
events = {}

def send(message):
    with out:
        sys.stdout.write(json.dumps(message) + "\n")
        sys.stdout.flush()

def load():
    with open(os.path.join(root, "fake-state.json")) as fh:
        return json.load(fh)

def save(value):
    with open(os.path.join(root, "fake-state.json"), "w") as fh:
        json.dump(value, fh)

def chunk(session, kind, message_id, text):
    send({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": session, "update": {
        "sessionUpdate": kind, "messageId": message_id, "content": {"type": "text", "text": text}}}})

def tool(session, call, status, final):
    update = {"sessionUpdate": "tool_call" if status == "pending" else "tool_call_update", "toolCallId": call,
              "title": "bash", "kind": "other", "status": status, "rawInput": {"command": "true"}}
    if final:
        update["rawOutput"] = {"output": "ok"}
    send({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": session, "update": update}})

def prompt(message):
    session, request_id = message["params"]["sessionId"], message["id"]
    body = message["params"]["prompt"][0]["text"]
    entry = load()["sessions"].get(session)
    if entry is None:
        send({"jsonrpc": "2.0", "id": request_id, "error": {"code": -32602, "message": "session not found"}})
        return
    user, assistant, call = "msg_u%d" % request_id, "msg_a%d" % request_id, "call_%d" % request_id
    if body == "split":
        stored = [["user_split", user, "spl", "it"]]  # one message, replayed in two chunks
    elif body == "mixed":
        stored = [["user_message_chunk", user + "a", "mi"], ["user_message_chunk", user + "b", "xed"]]
    else:
        stored = [["user_message_chunk", user, body]]
    if body == "foreign":
        chunk("ses_" + "0" * 26, "user_message_chunk", user, body)
    else:
        chunk(session, "user_message_chunk", user, body)
    history, stop, text = entry["history"] + stored, "end_turn", "pong"
    event = events.setdefault(session, threading.Event())
    if body == "permission":
        send({"jsonrpc": "2.0", "id": "ask%d" % request_id, "method": "session/request_permission", "params": {
            "sessionId": session, "toolCall": {"toolCallId": call, "title": "bash", "kind": "other", "status": "pending"},
            "options": [{"optionId": "once", "kind": "allow_once", "name": "Allow once"}]}})
        events["ask%d" % request_id] = threading.Event()
        events["ask%d" % request_id].wait(30)
        tool(session, call, "pending", False)
        tool(session, call, "failed", True)
        history.append(["tool", call])
    elif body == "tool":
        tool(session, call, "pending", False)
        tool(session, call, "in_progress", False)
        while not os.path.exists(os.path.join(root, "release")) and not event.is_set():
            time.sleep(0.02)
        tool(session, call, "completed", True)
        history.append(["tool", call])
        text = "done"
    elif body == "hang":
        event.wait(30)
        stop, text = "cancelled", ""
    elif body == "refuse":
        stop, text = "refusal", ""
    if text:
        for piece in ("po", "ng") if text == "pong" else (text,):
            chunk(session, "agent_message_chunk", assistant, piece)
        history.append(["agent_message_chunk", assistant, text])
    save({"sessions": {**load()["sessions"], session: {**entry, "history": history}}})
    send({"jsonrpc": "2.0", "id": request_id, "result": {"stopReason": stop, "usage": {}}})

def answer(message):
    with open(os.path.join(root, "fake-answers.jsonl"), "a") as fh:
        fh.write(json.dumps({"id": message.get("id"), "result": message.get("result"), "error": message.get("error")}) + "\n")
    if isinstance(message.get("id"), str) and message["id"] in events:
        events[message["id"]].set()

def replay(session, entry):
    for kind, ident, *rest in entry["history"]:
        if kind == "tool":
            tool(session, ident, "pending", False)
            tool(session, ident, "completed", True)
        elif kind == "user_split":
            for piece in rest:
                chunk(session, "user_message_chunk", ident, piece)
        else:
            chunk(session, kind, ident, rest[0])

for line in sys.stdin:
    message = json.loads(line)
    if "method" not in message:
        answer(message)
        continue
    method, request_id = message["method"], message.get("id")
    if method == "session/prompt":
        threading.Thread(target=prompt, args=(message,), daemon=True).start()
        continue
    if method == "session/cancel":
        events.setdefault(message["params"]["sessionId"], threading.Event()).set()
        continue
    if method == "initialize":
        send({"jsonrpc": "2.0", "id": request_id, "result": {
            "protocolVersion": 1, "agentCapabilities": {"loadSession": "noload" not in modes},
            "agentInfo": {"name": "Other" if "agent" in modes else "OpenCode", "version": "1.19.6"}}})
        if "garbage" in modes:
            sys.stdout.write("not json\n")
            sys.stdout.flush()
        continue
    sessions = load()["sessions"] if os.path.exists(os.path.join(root, "fake-state.json")) else {}
    if method == "session/new":
        session = "ses_" + secrets.token_hex(13)
        save({"sessions": {**sessions, session: {"cwd": root, "history": []}}})
        send({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": session, "update": {
            "sessionUpdate": "available_commands_update", "availableCommands": []}}})
        send({"jsonrpc": "2.0", "id": request_id, "result": {"sessionId": session, "configOptions": []}})
        if "exit" in modes:
            sys.exit(3)
    elif method == "session/list":
        send({"jsonrpc": "2.0", "id": request_id, "result": {"sessions": [
            {"sessionId": sid, "cwd": item["cwd"], "title": "", "updatedAt": ""} for sid, item in sessions.items()]}})
    elif method == "session/load":
        session = message["params"]["sessionId"]
        if session not in sessions:
            send({"jsonrpc": "2.0", "id": request_id, "error": {"code": -32603, "message": "Internal error"}})
        else:
            replay(session, sessions[session])
            if "foreign" in modes:
                chunk("ses_" + "0" * 26, "agent_message_chunk", "msg_foreign", "elsewhere")
            send({"jsonrpc": "2.0", "id": request_id, "result": {"configOptions": []}})
    elif method == "session/close":
        send({"jsonrpc": "2.0", "id": request_id, "result": {}})
    else:
        send({"jsonrpc": "2.0", "id": request_id, "error": {"code": -32601, "message": "Method not found"}})
if "stubborn" in modes:
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    subprocess.Popen(["sleep", "300"])
    time.sleep(600)
'''


def _wait_for(done, timeout=10.0):
    end = time.monotonic() + timeout
    while not done():
        assert time.monotonic() < end, "fake did not reach the expected state"
        time.sleep(0.02)


def _run(driver, body, *, reply=True):
    try:
        return driver.run(body, delivery_id="delivery-" + body, reply=reply)
    except Exception as exc:  # reported as a value so worker threads cannot hide it
        return exc


@pytest.fixture
def fake(tmp_path):
    root, home, state_dir, bin_dir = tmp_path / "work", tmp_path / "home", tmp_path / "state", tmp_path / "bin"
    for directory in (root, state_dir, bin_dir, home / ".config" / "opencode"):
        directory.mkdir(parents=True)
    config = home / ".config" / "opencode" / "opencode.json"
    config.write_text(json.dumps(_PINNED), encoding="utf-8")
    server = tmp_path / "fake_acp.py"
    server.write_text(_FAKE, encoding="utf-8")
    launcher = bin_dir / "opencode"
    launcher.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{server}" "$@"\n', encoding="utf-8")
    launcher.chmod(launcher.stat().st_mode | stat.S_IXUSR)
    drivers = []

    def options(**changes):
        values = {"provider": "opencode", "actor": "demo", "cwd": str(root), "home": str(home), "state_dir": str(state_dir),
                  "argv": [str(launcher)], "env": {}}
        for key, value in changes.items():
            values[key] = {**values[key], **value} if key == "env" and value is not None else value
        return {key: value for key, value in values.items() if value is not None}

    def driver(mode="", **changes):
        values = options(**changes)
        if mode:
            values["env"] = {**values["env"], "FAKE_MODE": mode}
        made = opencode.Driver(values)
        drivers.append(made)
        return made

    def sessions():
        path = root / "fake-state.json"
        return json.loads(path.read_text(encoding="utf-8"))["sessions"] if path.exists() else {}

    def save(sessions):
        (root / "fake-state.json").write_text(json.dumps({"sessions": sessions}), encoding="utf-8")

    def answers():
        path = root / "fake-answers.jsonl"
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []

    yield SimpleNamespace(root=root, home=home, config=config, options=options, driver=driver, sessions=sessions,
                          save=save, answers=answers)
    for made in drivers:
        made.destroy()


# -- startup arguments, options and approvals

def test_validate_keeps_model_agent_logging_and_plugin_arguments():
    opencode.validate(["opencode"])
    opencode.validate(["/opt/opencode/bin/opencode", "--pure", "--print-logs", "--log-level=DEBUG", "-m", "x/y",
                       "--model=x/y", "--agent", "build", "--agent=reviewer"])


@pytest.mark.parametrize("argv, reason", [
    (["opencode", "-s", "ses_1"], "selects a session"), (["opencode", "--session=ses_1"], "selects a session"),
    (["opencode", "-c"], "selects a session"), (["opencode", "--continue"], "selects a session"),
    (["opencode", "--fork"], "selects a session"), (["opencode", "--prompt", "hi"], "selects a session"),
    (["opencode", "attach", "http://127.0.0.1:4096"], "not supported"), (["opencode", "run", "hi"], "not supported"),
    (["opencode", "serve"], "not supported"), (["opencode", "acp"], "not supported"),
    (["opencode", "--auto"], "not supported"), (["opencode", "--port", "4096"], "not supported"),
    (["opencode", "--hostname", "127.0.0.1"], "not supported"), (["opencode", "--mdns"], "not supported"),
    (["opencode", "--cors", "*"], "not supported"), (["opencode", "--cwd", "/tmp"], "not supported"),
    (["opencode", "/some/project"], "not supported"), (["opencode", "--mini"], "not supported"),
    (["opencode", "--log-level", "LOUD"], "not supported"), (["opencode", "--model"], "not supported"),
    (["opencode", "--pure=yes"], "not supported"), (["./opencode"], "absolute path"),
    ([], "non-empty"), (["opencode", ""], "non-empty"), (["opencode", 5], "non-empty"), ("opencode", "non-empty"),
])
def test_validate_refuses_every_other_startup_argument(argv, reason):
    with pytest.raises(ValueError, match=reason):
        opencode.validate(argv)


@pytest.mark.parametrize("change, reason", [
    ({"provider": "pi"}, "provider"), ({"actor": " "}, "actor"), ({"cwd": "relative"}, "absolute path"),
    ({"home": "/nonexistent/opencode-home"}, "not a directory"), ({"state_dir": None}, "options must be exactly"),
    ({"argv": ["opencode", "--continue"]}, "selects a session"), ({"argv": ["missing-opencode-binary"]}, "executable"),
    ({"argv": ["missing-opencode-binary"], "env": {"PATH": "/nonexistent/bin"}}, "executable"),
    ({"env": {"HOME": "/elsewhere"}}, "HOME conflicts"), ({"env": {"BAD-NAME": "x"}}, "env"), ({"env": {"PATH": 5}}, "env"),
    ({"extra": 1}, "options must be exactly"),
])
def test_driver_refuses_invalid_options(fake, change, reason):
    with pytest.raises(ValueError, match=reason):
        fake.driver(**change)


@pytest.mark.parametrize("config, extra, pinned", [
    ({}, {}, False),
    ({"permission": {"*": "ask"}}, {}, False),
    ({"agent": {"build": {"permission": {"*": "ask"}}}}, {}, True),
    ({"agent": {"build": {"permission": {"*": "deny"}}}}, {}, True),
    ({"agent": {"build": {"permission": _FULL}}}, {}, True),
    ({"agent": {"build": {"permission": {"bash": "ask"}}}}, {}, False),
    ({"agent": {"build": {"permission": {"*": "ask", "edit": "allow"}}}}, {}, False),
    ({"agent": {"build": {"permission": {"*": "ask"}}}}, {"OPENCODE_PERMISSION": '{"bash": "allow"}'}, False),
    ({"agent": {"build": {"permission": {"*": "ask"}}}}, {"OPENCODE_PERMISSION": '{"bash": {"git status": "allow"}}'}, False),
    ({"agent": {"build": {"permission": {"*": "ask"}}}, "permission": {"bash": "allow"}}, {}, False),
    ({"agent": {"build": {"permission": {"*": "ask"}}}, "permission": {"bash": "ask"}}, {}, True),
    ({"agent": {"plan": {"permission": {"*": "ask"}}}}, {}, False),
    ({"agent": {"build": {"permission": {"*": "ask"}}}, "extends": "/other/config.json"}, {}, False),
    ({}, {"OPENCODE_CONFIG_CONTENT": json.dumps(_PINNED)}, True),
])
def test_worker_stays_disabled_until_the_agent_asks_before_side_effects(fake, config, extra, pinned):
    fake.config.write_text(json.dumps(config), encoding="utf-8")
    if pinned:
        fake.driver(env=extra).open()
        return
    with pytest.raises(ValueError, match="permissions_unpinned"):
        fake.driver(env=extra)


def test_project_config_cannot_relax_the_private_profile(fake):
    project = fake.root / ".opencode"
    project.mkdir()
    (project / "opencode.jsonc").write_text('{ "agent": { "build": { "permission": { "bash": "allow" } } } } // relaxed\n', encoding="utf-8")
    with pytest.raises(ValueError, match="permissions_unpinned"):
        fake.driver()


def test_profile_is_required_for_the_agent_the_worker_runs(fake):
    fake.config.write_text(json.dumps({"agent": {"reviewer": {"permission": {"*": "ask"}}}}), encoding="utf-8")
    with pytest.raises(ValueError, match="agent 'build'"):
        fake.driver()
    fake.driver(argv=[fake.options()["argv"][0], "--agent=reviewer"])


# -- fresh session, tasks and native idle

def test_fresh_open_confirms_one_session_and_reports_native_idle(fake):
    driver = fake.driver()
    driver.open()
    probe = driver.probe()
    assert probe["idle"] is True and probe["reason"] == "fresh"
    assert opencode._SESSION_ID.fullmatch(probe["session_id"]) and len(probe["revision"]) == 64
    assert probe["pid"] == driver._proc.pid and list(fake.sessions()) == [probe["session_id"]]
    assert driver.checkpoint() == {"opencode_agent_version": "1.19.6", "opencode_work_dir": os.path.realpath(str(fake.root))}


def test_run_returns_final_text_and_probe_tracks_the_settling_task(fake):
    driver = fake.driver()
    driver.open()
    assert driver.run("hello", delivery_id="d1", reply=True) == "pong"
    assert driver.run("hello", delivery_id="d2", reply=False) == "pong"
    probe = driver.probe()
    assert probe["idle"] is True and probe["reason"] == "idle"
    after_one = probe["revision"]
    outcome = []
    worker = threading.Thread(target=lambda: outcome.append(_run(driver, "tool")))
    worker.start()
    _wait_for(lambda: driver.probe()["reason"] == "task_running")
    pending = driver.probe()
    assert pending["idle"] is False and pending["revision"] == after_one
    (fake.root / "release").touch()
    worker.join(10)
    assert outcome == ["done"]
    settled = driver.probe()
    assert settled["idle"] is True and settled["reason"] == "idle" and settled["revision"] != after_one


def test_tasks_never_overlap_and_close_refuses_a_busy_worker(fake):
    driver = fake.driver()
    driver.open()
    outcome = []
    worker = threading.Thread(target=lambda: outcome.append(_run(driver, "tool", reply=False)))
    worker.start()
    _wait_for(lambda: driver.probe()["reason"] == "task_running")
    with pytest.raises(RuntimeError, match="opencode_residency_busy"):
        driver.close()
    (fake.root / "release").touch()
    # The next task waits for the running one instead of being queued next to it.
    assert _run(driver, "hello") == "pong"
    worker.join(10)
    assert outcome == ["done"]
    assert driver.probe()["idle"] is True


def test_unsettled_tool_keeps_the_worker_awake(fake):
    driver = fake.driver()
    driver.open()
    outcome = []
    worker = threading.Thread(target=lambda: outcome.append(_run(driver, "tool")))
    worker.start()
    _wait_for(lambda: "in_progress" in driver._tools.values())
    assert driver.probe()["reason"] == "task_running"
    (fake.root / "release").touch()
    worker.join(10)
    assert outcome == ["done"] and list(driver._tools.values()) == ["completed"]
    driver._tools[next(iter(driver._tools))] = "in_progress"  # a lost final update must never read as idle
    probe = driver.probe()
    assert probe["idle"] is False and probe["reason"] == "tool_pending"


def test_prompt_is_confirmed_only_by_the_whole_user_message(fake):
    driver = fake.driver()
    driver.open()
    assert _run(driver, "split") == "pong"  # chunks of one message are joined before the comparison
    assert _run(driver, "mixed").args == ("opencode_residency_prompt_unconfirmed",)  # separate messages are never joined
    assert _run(driver, "foreign").args == ("opencode_residency_session_mismatch",)  # another session's echo is no receipt


def test_waiting_reports_bounded_stage_codes_only(fake):
    driver = fake.driver()
    driver.open()
    assert driver.waiting() == ""
    outcome = []
    worker = threading.Thread(target=lambda: outcome.append(_run(driver, "tool")))
    worker.start()
    _wait_for(lambda: driver.waiting().startswith("opencode_residency_wait_prompt:eo:"))
    stage, flags, seconds = driver.waiting().split(":")
    assert stage == "opencode_residency_wait_prompt" and flags == "eo" and seconds.isdigit()
    (fake.root / "release").touch()
    worker.join(10)
    assert outcome == ["done"] and driver.waiting() == ""


def test_permission_request_is_refused_without_approving_or_hanging(fake):
    driver = fake.driver()
    driver.open()
    assert driver.run("permission", delivery_id="d1", reply=True) == "pong"
    assert [(answer["id"].startswith("ask"), answer["result"], answer["error"]) for answer in fake.answers()] == [
        (True, {"outcome": {"outcome": "cancelled"}}, None)]
    assert driver.probe()["idle"] is True


def test_cancel_settles_only_the_running_task(fake):
    driver = fake.driver()
    driver.open()
    outcome = []
    worker = threading.Thread(target=lambda: outcome.append(_run(driver, "hang")))
    worker.start()
    _wait_for(lambda: driver.probe()["reason"] == "task_running")
    assert driver.probe()["idle"] is False
    driver.cancel()
    worker.join(10)
    assert [type(item) for item in outcome] == [RuntimeError] and str(outcome[0]) == "opencode_residency_task_cancelled"
    probe = driver.probe()
    assert probe["idle"] is True and probe["reason"] == "idle_cancelled"
    driver.cancel()
    assert _run(driver, "hello") == "pong"
    assert _run(driver, "refuse").args == ("opencode_residency_task_refusal",)
    assert driver.probe()["reason"] == "idle_refusal"


# -- resume

def _checkpoint(fake):
    driver = fake.driver()
    driver.open()
    driver.run("hello", delivery_id="d1", reply=True)
    probe = driver.probe()
    driver.close()
    return driver, {"session_id": probe["session_id"], "revision": probe["revision"]}


def test_resume_replays_the_same_history_and_continues_the_session(fake):
    first, checkpoint = _checkpoint(fake)
    resumed = fake.driver()
    resumed.open(checkpoint)
    probe = resumed.probe()
    assert probe["idle"] is True and probe["reason"] == "idle" and probe["revision"] == checkpoint["revision"]
    assert resumed.run("hello", delivery_id="d2", reply=True) == "pong"
    advanced = dict(checkpoint, revision=resumed.probe()["revision"])
    assert advanced["revision"] != checkpoint["revision"]
    assert list(fake.sessions()) == [checkpoint["session_id"]]
    with pytest.raises(RuntimeError, match="revision_mismatch"):
        first.open(checkpoint)  # the session moved on, so the stale checkpoint is refused
    first.open(advanced)  # a closed driver may be reopened
    assert first.probe()["session_id"] == checkpoint["session_id"]


@pytest.mark.parametrize("change, mode, reason", [
    ("history", "", "revision_mismatch"), ("missing", "", "session_unavailable"), ("cwd", "", "work_dir_mismatch"),
    ("foreign", "foreign", "session_mismatch"), ("noload", "noload", "agent_unsupported"),
    ("agent", "agent", "agent_unsupported"), ("session", "", "session_unavailable"), ("garbage", "garbage", "protocol_invalid"),
])
def test_resume_refuses_anything_but_the_exact_checkpointed_session(fake, change, mode, reason):
    _, checkpoint = _checkpoint(fake)
    sessions = fake.sessions()
    if change == "history":
        sessions[checkpoint["session_id"]]["history"].append(["agent_message_chunk", "msg_x", "extra"])
    elif change == "missing":
        del sessions[checkpoint["session_id"]]
    elif change == "cwd":
        sessions[checkpoint["session_id"]]["cwd"] = str(fake.home)
    elif change == "session":
        checkpoint["session_id"] = "ses_0123456789abcdef0123456789"
    fake.save(sessions)
    resumed = fake.driver(mode)
    with pytest.raises(RuntimeError, match=reason):
        resumed.open(checkpoint)
    assert resumed._proc is None


@pytest.mark.parametrize("checkpoint", ["ses_1", {"session_id": "latest"}, {"session_id": "ses_0123456789abcdef0123456789"},
                                        {"session_id": "ses_0123456789abcdef0123456789", "revision": 5}])
def test_checkpoint_must_name_one_native_session(fake, checkpoint):
    with pytest.raises(ValueError, match="checkpoint"):
        fake.driver().open(checkpoint)


# -- child lifecycle

def test_child_exit_fails_closed(fake):
    driver = fake.driver(mode="exit")
    with pytest.raises(RuntimeError, match="child_exited"):
        driver.open()
    assert driver._proc is None
    driver = fake.driver()
    driver.open()
    os.kill(driver._proc.pid, 9)
    _wait_for(lambda: isinstance(_run(driver, "hello"), RuntimeError))
    with pytest.raises(RuntimeError, match="child_exited"):
        driver.probe()


def test_close_is_cooperative_and_verifies_the_exit(fake):
    driver = fake.driver()
    driver.open()
    pid = driver._proc.pid
    driver.close()
    driver.close()
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)
    with pytest.raises(ProcessLookupError, match="not_running"):
        driver.probe()


def test_close_leaves_a_child_that_ignores_stdin_eof_running_and_reported(fake, monkeypatch):
    monkeypatch.setattr(opencode, "_CLOSE_BUDGET", 0.5)
    driver = fake.driver(mode="stubborn")
    driver.open()
    pid = driver._proc.pid
    with pytest.raises(TimeoutError, match="close_unconfirmed"):
        driver.close()
    assert driver._proc is not None and driver._proc.pid == pid
    os.kill(pid, 0)


def test_failed_open_of_an_uncooperative_child_never_leaks_it(fake, monkeypatch):
    monkeypatch.setattr(opencode, "_CLOSE_BUDGET", 0.5)
    driver = fake.driver(mode="garbage,stubborn")
    with pytest.raises(RuntimeError, match="open_failed_child_kept_running"):
        driver.open()
    assert driver._proc is None
