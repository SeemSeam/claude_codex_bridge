"""Resident Cursor driver against a deterministic ACP stand-in.

The stand-in keeps the habits of Cursor Agent's ACP mode that the driver
depends on: ``initialize`` advertises ``loadSession`` and session listing but
no agent info, ``session/new`` mints a UUID, ``session/load`` replays the
stored conversation as ``session/update`` notifications (tool calls under
``replay-*`` ids) before it answers, ``session/prompt`` streams a turn without
message ids and answers with the stop reason, a permission request waits for
the client, ``session/cancel`` ends the pending prompt, and stdin EOF ends the
process. Sessions persist in the work directory so a later driver resumes one.

The policy gate keeps Cursor blocked (``availability.BLOCKERS``) until its
live replay and exit are proven, so these tests exercise the kept driver
directly and pin the gate.
"""
from __future__ import annotations

import hashlib
import json
import os
import sys
import threading
import time
import uuid

import pytest

from provider_backends.residency import availability, cursor

_FAKE = r'''
import json, os, sys, threading, time, uuid
modes = set(os.environ.get("FAKE_MODE", "").split(","))
root = os.getcwd()
state_path = os.path.join(root, "fake-state.json")
out = threading.Lock()
answered = {}
cancel_event = threading.Event()
CHUNKS = {"user": "user_message_chunk", "agent": "agent_message_chunk", "thought": "agent_thought_chunk"}

def send(message):
    with out:
        sys.stdout.write(json.dumps(message) + "\n")
        sys.stdout.flush()

def load():
    with open(state_path) as fh:
        return json.load(fh)

def save(value):
    with open(state_path, "w") as fh:
        json.dump(value, fh)

def log(name, value):
    path = os.path.join(root, name)
    try:
        with open(path) as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        data = []
    data.append(value)
    with open(path, "w") as fh:
        json.dump(data, fh)

def update(session, event, **fields):
    send({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": session, "update": dict(fields, sessionUpdate=event)}})

def chunk(session, kind, text):
    update(session, kind, content={"type": "text", "text": text})

def tool(session, call, status, final):
    if status == "pending":
        update(session, "tool_call", toolCallId=call, title="`true`", kind="execute", status="pending", rawInput={"command": "true"})
        return
    fields = {"toolCallId": call, "status": status}
    if final:
        fields.update(content=[{"type": "content", "content": {"type": "text", "text": "ok"}}], rawOutput={"output": "ok"})
    update(session, "tool_call_update", **fields)

TOOL = {"kind": "tool", "title": "`true`", "tool_kind": "execute", "rawInput": {"command": "true"},
        "content": [{"type": "content", "content": {"type": "text", "text": "ok"}}], "rawOutput": {"output": "ok"}}

def replay(session, history):
    for index, entry in enumerate(history):
        if entry["kind"] == "tool":
            call = "replay-%d" % index
            update(session, "tool_call", toolCallId=call, title=entry["title"], kind=entry["tool_kind"], rawInput=entry["rawInput"])
            update(session, "tool_call_update", toolCallId=call, status="completed", content=entry["content"], rawOutput=entry["rawOutput"])
        else:
            chunk(session, CHUNKS[entry["kind"]], entry["text"])

def prompt(message):
    session, body = message["params"]["sessionId"], message["params"]["prompt"][0]["text"]
    state = load()
    history = state["sessions"][session]["history"]
    history.append({"kind": "user", "text": body})
    if "ASK" in body:
        send({"jsonrpc": "2.0", "id": "perm-1", "method": "session/request_permission", "params": {
            "sessionId": session, "toolCall": {"toolCallId": "t1", "title": "`true`", "kind": "execute", "status": "pending"}}})
        answered.setdefault("perm-1", threading.Event()).wait(10)
        chunk(session, "agent_message_chunk", "denied")
        history.append({"kind": "agent", "text": "denied"})
    elif "SLOW" in body:
        tool(session, "c1", "pending", False)
        tool(session, "c1", "in_progress", False)
        cancel_event.wait(20)
        if cancel_event.is_set():
            save(state)
            return send({"jsonrpc": "2.0", "id": message["id"], "result": {"stopReason": "cancelled"}})
        history.append(TOOL)
    elif "EMPTY" in body:
        pass
    else:
        tool(session, "c1", "pending", False)
        tool(session, "c1", "in_progress", False)
        tool(session, "c1", "completed", True)
        history.append(TOOL)
        for text in ("The ", "answer"):
            chunk(session, "agent_message_chunk", text)
        history.append({"kind": "agent", "text": "The answer"})
    save(state)
    send({"jsonrpc": "2.0", "id": message["id"], "result": {"stopReason": "end_turn"}})

def dispatch(message):
    method, params = message.get("method"), message.get("params") or {}
    log("methods.json", method)
    if method == "initialize":
        result = {"protocolVersion": 2 if "v2" in modes else 1, "authMethods": [{"id": "cursor_login", "name": "Cursor Login"}],
                  "agentCapabilities": {"loadSession": "no_load" not in modes, "sessionCapabilities": {"list": {}}}}
    elif method == "session/new":
        if "auth" in modes:
            return send({"jsonrpc": "2.0", "id": message["id"], "error": {"code": -32000, "message": "Authentication required"}})
        session = str(uuid.uuid4())
        state = load()
        state["sessions"][session] = {"cwd": params["cwd"], "history": []}
        save(state)
        result = {"sessionId": session, "modes": {}, "models": {}, "configOptions": []}
    elif method == "session/load":
        entry = load()["sessions"].get(params["sessionId"])
        if entry is None:
            return send({"jsonrpc": "2.0", "id": message["id"], "error": {"code": -32602, "message": "Session not found"}})
        if "drop_replay" not in modes:
            replay(params["sessionId"], entry["history"])
        result = {"modes": {}, "models": {}, "configOptions": []}
        threading.Timer(0.05, lambda: update(params["sessionId"], "available_commands_update", availableCommands=[])).start()
    elif method == "session/list":
        result = {"sessions": [{"sessionId": key, "cwd": "/elsewhere" if "foreign_cwd" in modes else value["cwd"], "title": "t",
                                "updatedAt": "2026-12-16T00:00:00.000Z"} for key, value in load()["sessions"].items()
                               if "foreign_cwd" in modes or value["cwd"] == params.get("cwd")]}
        if "exit" in modes:
            threading.Timer(0.5, lambda: os._exit(3)).start()
    elif method == "session/prompt":
        return prompt(message)
    else:
        return send({"jsonrpc": "2.0", "id": message["id"], "error": {"code": -32601, "message": "Method not found"}})
    send({"jsonrpc": "2.0", "id": message["id"], "result": result})

def handle(message):
    # A scripting fault answers with an error instead of leaving the client waiting.
    try:
        return dispatch(message)
    except Exception as exc:
        send({"jsonrpc": "2.0", "id": message.get("id"), "error": {"code": -32603, "message": repr(exc)}})


def read():
    for line in sys.stdin:
        message = json.loads(line)
        if "method" not in message:
            log("answers.json", message)
            answered.setdefault(str(message["id"]), threading.Event()).set()
        elif "id" in message:
            threading.Thread(target=handle, args=(message,), daemon=True).start()
        elif message["method"] == "session/cancel":
            cancel_event.set()
    if "ignore_eof" not in modes:
        os._exit(0)

log("argv.json", sys.argv[1:])
threading.Thread(target=read, daemon=True).start()
threading.Timer(30, lambda: os._exit(0)).start()  # bound: a hung test ends with the child's exit
while True:
    time.sleep(60)
'''

_EMPTY = hashlib.sha256(cursor._DOMAIN).hexdigest()


def _options(tmp_path, modes="", reset=True):
    binary = tmp_path / "bin"
    binary.mkdir(exist_ok=True)
    agent = binary / "agent"
    agent.write_text("#!" + sys.executable + "\n" + _FAKE)
    agent.chmod(0o755)
    project = tmp_path / "project"
    project.mkdir(exist_ok=True)
    if reset:
        (project / "fake-state.json").write_text('{"sessions": {}}')
    for name in ("home", "state"):
        (tmp_path / name).mkdir(exist_ok=True)
    return {"provider": "cursor", "actor": "a1", "cwd": str(project), "home": str(tmp_path / "home"),
            "state_dir": str(tmp_path / "state"), "argv": ["agent"],
            "env": {"PATH": str(binary) + ":" + os.environ.get("PATH", ""), "FAKE_MODE": modes}}


def _logged(tmp_path, name):
    with open(tmp_path / "project" / name, encoding="utf-8") as stream:
        return json.load(stream)


def _running(driver) -> None:
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        try:
            if driver.probe()["reason"] == "task_running":
                return
        except RuntimeError:
            pass
        time.sleep(0.01)
    raise AssertionError("the task never started")


def _in_thread(results, call, *args, **kwargs):
    def target():
        try:
            results.append(call(*args, **kwargs))
        except Exception as exc:  # the reason code is the assertion
            results.append(str(exc))
    thread = threading.Thread(target=target)
    thread.start()
    return thread


def test_validate_keeps_model_selection_and_workspace_trust():
    cursor.validate(["agent", "--model", "gpt-5", "--trust"])
    cursor.validate(["/opt/cursor-agent", "--model=sonnet-4"])


@pytest.mark.parametrize("argv", [
    ["agent", "--resume"], ["agent", "-r", "chat"], ["agent", "--continue"], ["agent", "--force"], ["agent", "--yolo"],
    ["agent", "--auto-review"], ["agent", "--sandbox", "disabled"], ["agent", "--approve-mcps"], ["agent", "--api-key", "k"],
    ["agent", "--print"], ["agent", "--workspace", "/x"], ["agent", "--worktree"], ["agent", "acp"], ["agent", "login"],
    ["agent", "--model"], ["agent", ""], [], "agent", ["rel/agent"],
])
def test_validate_refuses_every_other_startup_argument(argv):
    with pytest.raises(ValueError):
        cursor.validate(argv)


@pytest.mark.parametrize("change", ["keys", "provider", "argv", "home", "cwd", "executable"])
def test_driver_refuses_invalid_options(tmp_path, change):
    options = _options(tmp_path)
    if change == "keys":
        options.pop("actor")
    elif change == "provider":
        options["provider"] = "droid"
    elif change == "argv":
        options["argv"] = ["agent", "--resume"]
    elif change == "home":
        options["env"]["HOME"] = "/elsewhere"
    elif change == "cwd":
        options["cwd"] = "project"
    else:
        options["argv"] = ["missing-agent"]
    with pytest.raises(ValueError):
        cursor.Driver(options)


def test_fresh_open_confirms_one_session_and_reports_native_idle(tmp_path):
    options = _options(tmp_path)
    driver = cursor.Driver(options)
    driver.open()
    probe = driver.probe()
    assert probe["idle"] is True and probe["reason"] == "fresh" and probe["pid"] > 0
    assert probe["revision"] == _EMPTY and uuid.UUID(probe["session_id"]).version == 4
    assert driver.checkpoint() == {"cursor_work_dir": os.path.realpath(options["cwd"])}
    assert _logged(tmp_path, "argv.json") == [["acp"]]
    assert _logged(tmp_path, "methods.json") == ["initialize", "session/new", "session/load", "session/list"]
    driver.close()


@pytest.mark.parametrize("reply", [False, True])
def test_run_returns_final_text_after_native_completion(tmp_path, reply):
    driver = cursor.Driver(_options(tmp_path))
    driver.open()
    before = driver.probe()["revision"]
    assert driver.run("hello", delivery_id="d1", reply=reply) == "The answer"
    probe = driver.probe()
    assert probe["idle"] is True and probe["reason"] == "idle" and probe["revision"] != before
    with pytest.raises(ValueError):
        driver.run(" ", delivery_id="d2", reply=reply)
    driver.close()


def test_task_that_streams_nothing_is_not_a_reply(tmp_path):
    driver = cursor.Driver(_options(tmp_path))
    driver.open()
    with pytest.raises(RuntimeError, match="^cursor_residency_task_unconfirmed$"):
        driver.run("EMPTY", delivery_id="d1", reply=False)
    assert driver.probe()["idle"] is True
    driver.close()


def test_permission_request_is_refused_without_approving(tmp_path):
    driver = cursor.Driver(_options(tmp_path))
    driver.open()
    assert driver.run("ASK please", delivery_id="d1", reply=False) == "denied"
    driver.close()
    assert [entry["result"] for entry in _logged(tmp_path, "answers.json")] == [{"outcome": {"outcome": "cancelled"}}]


def test_cancel_settles_only_the_running_task(tmp_path):
    driver = cursor.Driver(_options(tmp_path))
    driver.open()
    results = []
    thread = _in_thread(results, driver.run, "SLOW", delivery_id="d1", reply=False)
    _running(driver)
    driver.cancel()
    thread.join(15)
    assert results == ["cursor_residency_task_cancelled"] and driver.probe()["idle"] is True
    driver.cancel()  # nothing runs: a late cancel reaches no later task
    assert driver.run("again", delivery_id="d2", reply=False) == "The answer"
    driver.close()


def test_close_refuses_a_running_task_and_is_cooperative_when_idle(tmp_path):
    driver = cursor.Driver(_options(tmp_path))
    driver.open()
    results = []
    thread = _in_thread(results, driver.run, "SLOW", delivery_id="d1", reply=False)
    _running(driver)
    with pytest.raises(RuntimeError, match="^cursor_residency_busy$"):
        driver.close()
    driver.cancel()
    thread.join(15)
    driver.close()
    with pytest.raises((RuntimeError, ProcessLookupError)):
        driver.probe()


def test_resume_replays_the_same_history_and_continues_the_session(tmp_path):
    driver = cursor.Driver(_options(tmp_path))
    driver.open()
    driver.run("first", delivery_id="d1", reply=False)
    checkpoint = dict(driver.checkpoint(), session_id=driver.probe()["session_id"], revision=driver.probe()["revision"])
    driver.close()
    driver.open(checkpoint)  # the same worker wakes with the exact checkpoint
    probe = driver.probe()
    assert (probe["session_id"], probe["revision"], probe["idle"], probe["reason"]) == (checkpoint["session_id"], checkpoint["revision"], True, "idle")
    assert driver.run("second", delivery_id="d2", reply=True) == "The answer"
    assert driver.probe()["revision"] != checkpoint["revision"]
    driver.close()


def _settled(tmp_path):
    driver = cursor.Driver(_options(tmp_path))
    driver.open()
    driver.run("first", delivery_id="d1", reply=False)
    checkpoint = dict(driver.checkpoint(), session_id=driver.probe()["session_id"], revision=driver.probe()["revision"])
    driver.close()
    return checkpoint


@pytest.mark.parametrize("change, modes, reason", [
    ("history", "", "cursor_residency_revision_mismatch"),
    ("revision", "", "cursor_residency_revision_mismatch"),
    ("session", "", "cursor_residency_session_load_rejected"),
    ("work_dir", "", "cursor_residency_work_dir_mismatch"),
    ("no_revision", "", "cursor checkpoint needs"),
    ("bad_session", "", "cursor checkpoint needs"),
    ("", "drop_replay", "cursor_residency_revision_mismatch"),
    ("", "foreign_cwd", "cursor_residency_work_dir_mismatch"),
])
def test_resume_refuses_anything_but_the_exact_checkpointed_session(tmp_path, change, modes, reason):
    checkpoint = _settled(tmp_path)
    options = _options(tmp_path, modes, reset=False)  # the settled session must survive
    state_path = tmp_path / "project" / "fake-state.json"
    if change == "history":  # the native history moved on without this worker
        state = json.loads(state_path.read_text())
        state["sessions"][checkpoint["session_id"]]["history"].append({"kind": "agent", "text": "elsewhere"})
        state_path.write_text(json.dumps(state))
    elif change == "revision":
        checkpoint["revision"] = "0" * 64
    elif change in ("session", "bad_session"):
        checkpoint["session_id"] = str(uuid.uuid4()) if change == "session" else "latest"
    elif change == "work_dir":
        checkpoint["cursor_work_dir"] = "/elsewhere"
    elif change == "no_revision":
        checkpoint.pop("revision")
    driver = cursor.Driver(options)
    with pytest.raises(Exception, match="^" + reason):
        driver.open(checkpoint)
    with pytest.raises((RuntimeError, ProcessLookupError)):
        driver.probe()


def test_unauthenticated_child_is_refused_without_authenticate(tmp_path):
    driver = cursor.Driver(_options(tmp_path, "auth"))
    with pytest.raises(RuntimeError, match="^cursor_residency_auth_required$"):
        driver.open()
    assert "authenticate" not in _logged(tmp_path, "methods.json")
    driver.close()  # the refused child is gone


@pytest.mark.parametrize("modes", ["no_load", "v2"])
def test_agent_without_verified_session_load_is_refused(tmp_path, modes):
    driver = cursor.Driver(_options(tmp_path, modes))
    with pytest.raises(RuntimeError, match="^cursor_residency_agent_unsupported$"):
        driver.open()


def test_close_leaves_a_child_that_ignores_stdin_eof_running_and_reported(tmp_path):
    driver = cursor.Driver(_options(tmp_path, "ignore_eof"))
    driver.open()
    pid = driver.probe()["pid"]
    with pytest.raises(TimeoutError, match="^cursor_residency_close_unconfirmed$"):
        driver.close()
    os.kill(pid, 0)  # hibernation never signals; the child is left to the final teardown
    driver.destroy()
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return
        time.sleep(0.02)
    raise AssertionError("child survived destroy")


def test_child_exit_fails_closed(tmp_path):
    driver = cursor.Driver(_options(tmp_path, "exit"))
    driver.open()
    deadline, code = time.monotonic() + 10, ""
    while time.monotonic() < deadline and code not in ("cursor_residency_child_exited", "cursor_residency_not_running"):
        try:
            driver.probe()
        except (RuntimeError, ProcessLookupError) as exc:
            code = str(exc)
        time.sleep(0.02)
    assert code in ("cursor_residency_child_exited", "cursor_residency_not_running")


_UNVERIFIED = {"agy", "codebuddy", "copilot", "crush", "cursor", "deepseek", "droid", "dsh", "gemini", "grok",
               "kimi", "kiro", "mimo", "qoder", "qoderclicn", "qwen", "zai"}


def test_blockers_name_every_provider_without_a_verified_driver():
    assert set(availability.BLOCKERS) == set(availability.LAUNCHERS) == _UNVERIFIED
    assert all(code in availability.REASONS for code in availability.BLOCKERS.values())
    assert availability.blocker(" DROID ") == "acp_resume_unproven"
    assert availability.blocker("cursor") == "acp_lifecycle_unproven"  # until its live replay and exit are proven


def test_launchers_are_the_executables_ccb_already_starts():
    from provider_command_defaults import _PROVIDER_DEFAULT_EXECUTABLES

    # A Provider without a default executable is started under its own name.
    assert all(_PROVIDER_DEFAULT_EXECUTABLES.get(name, name) == executable for name, executable in availability.LAUNCHERS.items())


def test_policy_blocks_every_provider_of_the_matrix_and_reports_its_code():
    from provider_backends.residency import policy

    for provider, code in availability.BLOCKERS.items():
        assert policy.blocker(provider) == code and policy.supported(provider) is False
        with pytest.raises(ValueError):
            policy.driver(provider)
    # The kept Cursor driver stays loadable for its protocol tests; the policy gate does not select it.
    assert callable(cursor.Driver) and callable(cursor.validate)
