"""Claude Code residency driver: deterministic protocol and negative cases.

The fake executable below speaks the wire protocol observed from Claude Code
2.1.337 in an isolated namespace (env -i, temporary HOME/TMPDIR, ``unshare
-Urnpf --mount-proc``): ``initialize`` control handshake, ``command_lifecycle``
and replay echoes of the driver's message uuid, the ``api_retry`` notices Claude
Code reports while it retries a transient API error itself, one ``result`` per
message, ``resume_target_not_found`` before any control response, and unlinked
lifecycle markers appended around turns.  ``CCB_CLAUDE_RESIDENCY_SMOKE=1`` adds
the opt-in run of the residency smoke against the installed CLI, with one extra
refusal: a checkpoint whose native transcript is gone starts no blank session.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import sys
import threading
import time
from types import SimpleNamespace as NS
import uuid

import pytest

from provider_backends.residency import claude

FAKE_CLI = r'''import json, os, re, select, signal, subprocess, sys, time, traceback, uuid
from pathlib import Path

mode = os.environ.get("CCB_FAKE_CLAUDE_MODE", "normal")
ctl = Path(os.environ["CCB_FAKE_CLAUDE_DIR"])
sys.excepthook = lambda kind, value, tb: (ctl / "fake-error").write_text(
    "".join(traceback.format_exception(kind, value, tb)))
argv = sys.argv[1:]
(ctl / "args").write_text(json.dumps(argv))
if mode == "stubborn":
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
if mode == "tool":  # a tool that ignores TERM and can outlive its leader
    grandchild = subprocess.Popen([sys.executable, "-c",
        "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(300)"])
    (ctl / "tool.pid").write_text(str(grandchild.pid))
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
pending = b""
def read_line():
    global pending
    while b"\n" not in pending:
        chunk = os.read(0, 4096)
        if not chunk:
            line, pending = pending, b""
            return line
        pending += chunk
    line, _, pending = pending.partition(b"\n")
    return line + b"\n"

def out(message):
    sys.stdout.write(json.dumps(message) + "\n")
    sys.stdout.flush()

def record(path, sid, **fields):
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a") as stream:
        stream.write(json.dumps(dict(fields, sessionId=sid)) + "\n")

key = re.sub(r"[^A-Za-z0-9]", "-", os.path.realpath(os.getcwd()))
config = os.environ.get("CLAUDE_CONFIG_DIR") or os.path.join(os.environ["HOME"], ".claude")
sid = argv[argv.index("--session-id") + 1] if "--session-id" in argv else None
if "--resume" in argv:
    sid = argv[argv.index("--resume") + 1]
path = Path(config) / "projects" / key / (sid + ".jsonl")
if "--resume" in argv:
    if mode == "vanish":
        path.unlink(missing_ok=True)
    if not path.is_file():
        out({"type": "result", "subtype": "error_during_execution", "is_error": True, "num_turns": 0,
             "session_id": sid, "uuid": str(uuid.uuid4()), "errors": ["No conversation found"],
             "startup_failure_reason": "resume_target_not_found", "result_index": 0})
        sys.stderr.write("No conversation found with session ID: %s\n" % sid)
        sys.exit(1)
    for marker in ("mode", "api-request-route", "cost-state"):  # startup markers Claude Code appends
        record(path, sid, type=marker)
if mode == "exit":
    sys.exit(3)

def interrupt(request_id):
    (ctl / "interrupt").write_text(request_id)
    out({"type": "control_response", "response": {"subtype": "success", "request_id": request_id}})

while True:
    line = read_line()
    if not line:
        break
    message = json.loads(line)
    if message.get("type") == "control_request":
        request, rid = message["request"], message["request_id"]
        subtype = request.get("subtype")
        if subtype == "initialize":
            if mode != "hang":
                out({"type": "control_response", "response": {"subtype": "success", "request_id": rid,
                     "pending_permission_requests": [], "pending_user_dialog_requests": [],
                     "response": {"pid": os.getpid(), "claude_code_version": "0.0.0-fake", "session_state": "idle",
                                  "current_permission_mode": "default"}}})
                out({"type": "system", "subtype": "background_tasks_changed", "uuid": str(uuid.uuid4()),
                     "session_id": sid, "background_tasks": [{"id": 1}] if mode == "background" else []})
        elif subtype == "interrupt":
            interrupt(rid)
        else:
            out({"type": "control_response", "response": {"subtype": "error", "request_id": rid,
                 "error": "Unsupported control request subtype: %s" % subtype}})
        continue
    if message.get("type") != "user":
        continue
    interrupted = False
    text = message["message"]["content"][0]["text"]
    with open(ctl / "inbox", "a") as stream:  # every task the child was given
        stream.write(text + "\n")
    mid = message.get("uuid") or str(uuid.uuid4())
    for state in ("queued", "started"):
        out({"type": "command_lifecycle", "command_uuid": mid, "state": state, "uuid": str(uuid.uuid4()),
             "session_id": sid})
    out({"type": "system", "subtype": "init", "session_id": sid, "uuid": str(uuid.uuid4()),
         "permissionMode": "default", "cwd": os.getcwd()})
    record(path, sid, type="user", uuid=mid, parentUuid=None, timestamp="t1",
           message={"role": "user", "content": [{"type": "text", "text": text}]})
    record(path, sid, type="attachment", uuid=str(uuid.uuid4()), parentUuid=mid, attachment={"type": "queued_command"})
    out({"type": "user", "message": {"role": "user", "content": [{"type": "text", "text": text}]},
         "session_id": sid, "parent_tool_use_id": None, "uuid": mid, "isReplay": True})
    if mode == "permission":
        out({"type": "control_request", "request_id": "perm", "request": {"subtype": "can_use_tool",
             "tool_name": "Bash", "tool_use_id": "toolu_1", "tool_input": {"command": "ls"}}})
        (ctl / "permission").write_bytes(read_line())
    if text == "crash":  # the child dies mid-task without a result
        sys.exit(4)
    if mode == "foreign":
        out({"type": "result", "subtype": "success", "is_error": False, "result": "x", "session_id": sid,
             "uuid": str(uuid.uuid4()), "user_message_uuid": "00000000-0000-4000-8000-00000000dead", "result_index": 0})
        continue
    if mode.startswith("retry"):
        # Claude Code retries a transient API error itself: it reports every attempt on stdout
        # and in the transcript, and ends the turn only once one succeeds or it gives up.
        for attempt in (1, 2):
            record(path, sid, type="system", subtype="api_error", uuid=str(uuid.uuid4()), parentUuid=mid,
                   timestamp="t2", retryAttempt=attempt, maxRetries=10)
            out({"type": "system", "subtype": "api_error", "level": "error", "session_id": sid,
                 "uuid": str(uuid.uuid4()), "error": {"status": 502, "message": "Bad gateway"},
                 "retryInMs": 1000 * attempt, "retryAttempt": attempt, "maxRetries": 10, "source": "main",
                 "timestamp": "2026-12-17T00:00:00.000Z"})
            out({"type": "system", "subtype": "api_retry", "attempt": attempt, "max_retries": 10,
                 "retry_delay_ms": 1000 * attempt, "error_status": 502, "error": "API Error: 502 Bad gateway",
                 "session_id": sid})
        (ctl / "retried").write_text("2")
    # late_answer: an interrupt is acknowledged, yet the turn had already finished and its answer arrives later.
    gated, answered = mode in ("slow", "late_answer") or mode.startswith("retry"), mode == "late_answer"
    while gated and not (ctl / "release").exists() and not (interrupted and not answered):
        if select.select([0], [], [], 0.05)[0]:
            line = read_line()
            control = json.loads(line)
            if control.get("type") != "control_request":  # a later task is not this turn's to answer
                pending = line + pending
            elif control.get("request", {}).get("subtype") == "interrupt":
                interrupt(control["request_id"])
                interrupted = True
    if mode == "retry_fail":  # the retries ran out: the turn ends on the API error, under a "success" subtype
        out({"type": "result", "subtype": "success", "is_error": True, "result": "API Error: 502 Bad gateway",
             "session_id": sid, "uuid": str(uuid.uuid4()), "user_message_uuid": mid, "result_index": 0, "num_turns": 1,
             "api_error": "overloaded_error", "api_error_status": 502, "permission_denials": []})
        out({"type": "command_lifecycle", "command_uuid": mid, "state": "completed", "uuid": str(uuid.uuid4()),
             "session_id": sid})
        continue
    reply = "interrupted" if interrupted and not answered else "FAKE:" + text
    out({"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": reply}]},
         "session_id": sid, "parent_tool_use_id": None, "uuid": str(uuid.uuid4()), "user_message_uuid": mid})
    record(path, sid, type="assistant", uuid=str(uuid.uuid4()), parentUuid=mid,
           message={"role": "assistant", "content": [{"type": "text", "text": reply}]})
    record(path, sid, type="queue-operation", operation="enqueue")
    out({"type": "result", "subtype": "success", "is_error": interrupted and not answered, "result": reply,
         "session_id": sid, "uuid": str(uuid.uuid4()), "user_message_uuid": mid, "result_index": 0, "num_turns": 1,
         "permission_denials": []})
    out({"type": "command_lifecycle", "command_uuid": mid, "state": "cancelled" if interrupted and not answered
         else "completed", "uuid": str(uuid.uuid4()), "session_id": sid})
if mode == "stubborn":
    while True:
        time.sleep(1)
'''


def _until(predicate, timeout=10.0):
    deadline = time.monotonic() + timeout
    while not predicate():
        assert time.monotonic() < deadline, "condition was not reached in time"
        time.sleep(0.02)


def _dead(pid):
    """Gone, or a zombie that a non-reaping PID 1 still holds."""
    try:
        state = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
    except (FileNotFoundError, IndexError):
        return True
    return state in ("Z", "X")


@pytest.fixture
def worker(tmp_path, monkeypatch):
    for name, value in (("_SETTLE", 0.05), ("_START_BUDGET", 5.0), ("_CANCEL_BUDGET", 3.0),
                        ("_INTERRUPT_GRACE", 0.5), ("_TERM_BUDGET", 0.5), ("_CLOSE_BUDGET", 3.0)):
        monkeypatch.setattr(claude, name, value)
    state = tmp_path / "state"
    (state / "tmp").mkdir(parents=True)
    for name in ("bin", "home", "work"):
        (tmp_path / name).mkdir()
    cli = tmp_path / "bin" / "claude"
    cli.write_text(f"#!{sys.executable}\n" + FAKE_CLI)  # never a PATH-resolved interpreter
    cli.chmod(0o755)
    drivers = []

    def options(mode="normal", argv=(str(tmp_path / "bin" / "claude"), "--model", "opus"), **env):
        return {"provider": "claude", "actor": "alpha", "cwd": str(tmp_path / "work"), "home": str(tmp_path / "home"),
                "state_dir": str(state), "argv": list(argv),
                "env": {"PATH": str(tmp_path / "bin") + os.pathsep + os.environ["PATH"],
                        "CCB_FAKE_CLAUDE_MODE": mode, "CCB_FAKE_CLAUDE_DIR": str(tmp_path),
                        **env}}

    def driver(*args, **kwargs):
        created = claude.Driver(options(*args, **kwargs))
        drivers.append(created)
        return created

    yield NS(driver=driver, options=options, root=tmp_path)
    for created in drivers:
        try:
            created.destroy()
        except RuntimeError:
            pass
    crashed = tmp_path / "fake-error"
    if crashed.exists():
        pytest.fail("the fake Claude CLI crashed:\n" + crashed.read_text())


def _in_thread(call):
    outcome = []

    def target():
        try:
            outcome.append(("ok", call()))
        except Exception as exc:
            outcome.append(("error", exc))

    thread = threading.Thread(target=target, daemon=True)
    thread.start()
    return outcome


def _idle(driver, timeout=10.0):
    _until(lambda: driver.probe()["idle"], timeout)
    return driver.probe()


# -- launch command ---------------------------------------------------------

@pytest.mark.parametrize("argv", [
    [], ["-p"], ["claude", "-p"], ["claude", "--print"], ["claude", "--output-format", "json"],
    ["claude", "--input-format", "stream-json"], ["claude", "--replay-user-messages"], ["claude", "--verbose"],
    ["claude", "-c"], ["claude", "--continue"], ["claude", "-r"], ["claude", "--resume", "latest"],
    ["claude", "--session-id", "11111111-1111-4111-8111-111111111111"], ["claude", "--fork-session"],
    ["claude", "--from-pr"], ["claude", "--teleport"], ["claude", "--no-session-persistence"], ["claude", "--bare"],
    ["claude", "--safe-mode"], ["claude", "--restricted"], ["claude", "-w"], ["claude", "--worktree", "x"],
    ["claude", "--tmux"], ["claude", "--bg"], ["claude", "--remote-control"], ["claude", "--cloud"],
    ["claude", " summarize this"], ["claude", "mcp"], ["claude", "--model", "opus", "hello"],
    ["claude", "--future-flag"], ["claude", "--model"], ["claude", "--strict-mcp-config=yes"], ["claude", "claude"],
])
def test_validate_refuses_what_the_resident_transport_cannot_carry(argv):
    with pytest.raises(ValueError):
        claude.validate(argv)


def test_validate_carries_operator_options_unchanged():
    claude.validate(["claude", "--model", "opus", "--permission-mode", "bypassPermissions",
                     "--dangerously-skip-permissions", "--settings", '{"hooks":{}}', "--allowedTools", "Bash", "Edit",
                     "--setting-sources", "user,project,local", "--strict-mcp-config", "--effort=high", "-d"])
    claude.validate([sys.executable, __file__, "--model", "opus"])


def test_driver_refuses_an_environment_it_does_not_own(worker):
    base = worker.options()
    foreign = dict(base["env"], HOME="/elsewhere")
    with pytest.raises(ValueError, match="HOME"):
        claude.Driver(dict(base, env=foreign))
    with pytest.raises(ValueError, match="TMPDIR"):
        claude.Driver(dict(base, env=dict(base["env"], TMPDIR=os.path.dirname(str(worker.root)))))
    with pytest.raises(ValueError, match="CLAUDE_CONFIG_DIR"):
        claude.Driver(dict(base, env=dict(base["env"], CLAUDE_CONFIG_DIR="/elsewhere/.claude")))
    with pytest.raises(ValueError, match="options"):
        claude.Driver(dict(base, EXTRA="1"))


def test_driver_refuses_relative_and_unlaunchable_options(worker):
    with pytest.raises(ValueError):
        claude.Driver(dict(worker.options(), cwd="relative"))
    with pytest.raises(ValueError):
        claude.Driver(worker.options(argv=("claude-missing-binary",)))
    with pytest.raises(ValueError):
        claude.Driver(dict(worker.options(), provider="codex"))


# -- session proof ----------------------------------------------------------

def test_fresh_open_binds_an_unwritten_session(worker):
    driver = worker.driver()
    driver.open()
    probe = _idle(driver)
    assert claude._SESSION_ID.fullmatch(probe["session_id"])
    assert probe["revision"] == hashlib.sha256(b"").hexdigest() and probe["reason"] == "idle"
    assert not os.path.exists(probe["session_path"])
    assert probe["pid"] == driver._proc.pid
    with pytest.raises(ValueError):
        driver.checkpoint()
    assert json.loads((worker.root / "args").read_text())[-2:] == ["--session-id", probe["session_id"]]


def test_turn_text_history_and_idle(worker):
    driver = worker.driver()
    driver.open()
    assert driver.run("hi", delivery_id="d1", reply=True) == "FAKE:hi"
    probe = _idle(driver)
    checkpoint = driver.checkpoint()
    assert checkpoint["revision"] == probe["revision"] != hashlib.sha256(b"").hexdigest()
    assert checkpoint["leaf_id"] and Path(checkpoint["session_path"]).is_file()
    assert driver.run("again", delivery_id="d2", reply=True) == "FAKE:again"
    assert _idle(driver)["revision"] != checkpoint["revision"]


def test_resume_needs_the_exact_durable_history(worker):
    driver = worker.driver()
    driver.open()
    driver.run("remember this", delivery_id="d1", reply=True)
    probe = _idle(driver)
    checkpoint = dict(driver.checkpoint(), session_id=probe["session_id"])
    driver.close()
    with pytest.raises(RuntimeError, match="closed"):
        driver.probe()

    with pytest.raises(ValueError, match="claude_revision_mismatch"):
        worker.driver().open(dict(checkpoint, revision="0" * 64))
    with pytest.raises(ValueError, match="session_id is not a session uuid"):
        worker.driver().open(dict(checkpoint, session_id="latest"))
    unbound = {key: value for key, value in checkpoint.items() if key != "session_path"}
    with pytest.raises(ValueError, match="claude_transcript_missing"):
        worker.driver().open(dict(unbound, session_id=str(uuid.uuid4())))
    transcript = Path(checkpoint["session_path"])
    saved = transcript.read_bytes()
    transcript.write_bytes(saved + b"not json\n")
    with pytest.raises(claude.ClaudeProtocolError, match="claude_transcript_malformed"):
        worker.driver().open(checkpoint)
    transcript.write_bytes(saved)

    resumed = worker.driver()
    resumed.open(checkpoint)
    restored = _idle(resumed)
    assert restored["session_id"] == checkpoint["session_id"]
    assert restored["revision"] == checkpoint["revision"]  # startup markers are not history
    assert restored["pid"] != probe["pid"]
    assert json.loads((worker.root / "args").read_text())[-2:] == ["--resume", checkpoint["session_id"]]


def test_native_resume_failure_closes_the_child(worker):
    driver = worker.driver()
    driver.open()
    driver.run("remember this", delivery_id="d1", reply=True)
    session_id = _idle(driver)["session_id"]
    checkpoint = dict(driver.checkpoint(), session_id=session_id)
    driver.close()
    failed = worker.driver("vanish")
    with pytest.raises(claude.ClaudeProtocolError, match="resume_target_not_found"):
        failed.open(checkpoint)
    assert failed._proc is None
    assert not Path(checkpoint["session_path"]).exists()


def test_open_requires_the_initialize_handshake(worker):
    for mode in ("hang", "exit"):
        driver = worker.driver(mode)
        with pytest.raises(RuntimeError):
            driver.open()
        assert driver._proc is None


def test_child_exit_and_closed_driver_are_reported(worker):
    driver = worker.driver()
    driver.open()
    driver.destroy()
    with pytest.raises(RuntimeError, match="closed"):
        driver.probe()
    with pytest.raises(RuntimeError, match="closed"):
        driver.run("hi", delivery_id="d1", reply=True)
    exited = worker.driver("exit")
    with pytest.raises(RuntimeError):
        exited.open()
    with pytest.raises(RuntimeError, match="closed"):
        exited.probe()


def test_child_death_during_a_task_is_reported(worker):
    driver = worker.driver()
    driver.open()
    with pytest.raises(claude.ClaudeTaskError) as caught:
        driver.run("crash", delivery_id="d1", reply=True)
    assert caught.value.reason == "failed"
    probe = driver.probe()
    assert probe["idle"] is False and probe["reason"].startswith("fault:claude_child_exited")
    with pytest.raises(claude.ClaudeProtocolError):
        driver.run("hi", delivery_id="d2", reply=True)
    driver.close()


def test_close_is_cooperative_and_destroy_is_owned(worker):
    driver = worker.driver("stubborn")
    driver.open()
    pid = driver._proc.pid
    with pytest.raises(TimeoutError):
        driver.close()
    driver.destroy()
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)
    with pytest.raises(RuntimeError, match="closed"):
        driver.cancel()


def test_destroy_releases_the_whole_owned_process_group(worker):
    driver = worker.driver("tool")
    driver.open()
    tool, leader = int((worker.root / "tool.pid").read_text()), driver._proc.pid
    driver.destroy()
    assert driver._proc is None
    with pytest.raises(ProcessLookupError):
        os.kill(leader, 0)
    # A killed orphan is reaped by init.  Under a PID namespace pytest is PID 1
    # and does not reap, so the tool stays a zombie instead of disappearing.
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and not _dead(tool):
        time.sleep(0.02)
    assert _dead(tool), "the tool outlived its leader"


# -- tasks ------------------------------------------------------------------

def test_permission_requests_fail_closed(worker):
    driver = worker.driver("permission")
    driver.open()
    assert driver.run("run a tool", delivery_id="d1", reply=True) == "FAKE:run a tool"
    answer = json.loads((worker.root / "permission").read_bytes())
    assert answer["response"]["subtype"] == "success"
    assert answer["response"]["response"]["behavior"] == "deny"
    assert "updated_input" not in answer["response"]["response"]


@pytest.mark.parametrize("reply", [False, True])
def test_run_returns_only_after_native_completion(worker, reply):
    driver = worker.driver("slow")
    driver.open()
    outcome = _in_thread(lambda: driver.run("note this", delivery_id="d1", reply=reply))
    _until(lambda: driver.probe()["reason"] == "task_in_flight")
    time.sleep(0.2)
    assert outcome == []
    probe = driver.probe()
    assert probe["idle"] is False and probe["revision"] != hashlib.sha256(b"").hexdigest()
    with pytest.raises(RuntimeError, match="not idle"):
        driver.checkpoint()
    (worker.root / "release").touch()
    _until(lambda: outcome)
    assert outcome == [("ok", "FAKE:note this")]


def test_close_refuses_a_busy_worker_without_aborting(worker):
    driver = worker.driver("slow")
    driver.open()
    outcome = _in_thread(lambda: driver.run("long work", delivery_id="d1", reply=True))
    _until(lambda: driver.probe()["reason"] == "task_in_flight")
    with pytest.raises(RuntimeError, match="busy"):
        driver.close()
    assert not (worker.root / "interrupt").exists()
    (worker.root / "release").touch()
    _until(lambda: outcome)
    assert outcome == [("ok", "FAKE:long work")]
    driver.close()
    with pytest.raises(RuntimeError, match="closed"):
        driver.probe()


def test_cancel_aborts_only_the_current_task(worker):
    driver = worker.driver("slow")
    driver.open()
    driver.cancel()  # nothing is running: no interrupt may be sent
    assert not (worker.root / "interrupt").exists()
    outcome = _in_thread(lambda: driver.run("long work", delivery_id="d1", reply=True))
    _until(lambda: driver.probe()["reason"] == "task_in_flight")
    driver.cancel()
    _until(lambda: outcome)
    kind, error = outcome[0]
    assert kind == "error" and isinstance(error, claude.ClaudeTaskError) and error.reason == "cancelled"
    assert (worker.root / "interrupt").read_text()
    assert _idle(driver)["idle"]
    (worker.root / "release").touch()
    assert driver.run("next", delivery_id="d2", reply=True) == "FAKE:next"


def test_a_result_nobody_sent_through_the_driver_fails_closed(worker):
    driver = worker.driver("foreign")
    driver.open()
    with pytest.raises(claude.ClaudeTaskError) as caught:
        driver.run("hi", delivery_id="d1", reply=True)
    assert caught.value.reason == "failed"
    assert "claude_result_for_unknown_message" in caught.value.detail
    probe = driver.probe()
    assert probe["idle"] is False and probe["reason"].startswith("fault:")


def _inbox(worker):
    """Every task body the fake child was given."""
    path = worker.root / "inbox"
    return path.read_text().splitlines() if path.exists() else []


def test_native_api_retries_keep_the_task_in_flight_until_its_late_result(worker):
    """Claude Code retries a transient 502 itself before the turn ends: the driver
    neither resends nor interrupts the task, and takes the late result once."""
    driver = worker.driver("retry")
    driver.open()
    outcome = _in_thread(lambda: driver.run("late answer", delivery_id="d1", reply=True))
    _until(lambda: (worker.root / "retried").exists())
    time.sleep(0.2)
    assert outcome == []  # the retry notices are not a result
    probe = driver.probe()
    assert probe["idle"] is False and probe["reason"] == "task_in_flight"
    with pytest.raises(RuntimeError, match="busy"):  # a task in flight is never torn down
        driver.close()
    with pytest.raises(RuntimeError, match="not idle"):
        driver.checkpoint()
    assert _inbox(worker) == ["late answer"] and not (worker.root / "interrupt").exists()

    (worker.root / "release").touch()
    _until(lambda: outcome)
    assert outcome == [("ok", "FAKE:late answer")]
    idle = _idle(driver)
    assert idle["reason"] == "idle" and driver.checkpoint()["revision"] == idle["revision"]  # the retried turn is history
    assert driver.run("next", delivery_id="d2", reply=True) == "FAKE:next"
    assert _inbox(worker) == ["late answer", "next"]


def test_final_native_api_error_after_retries_is_never_a_success(worker):
    """A turn that ran out of retries ends in a ``result`` whose subtype still reads
    ``success``: only ``is_error`` makes the driver report it as an error."""
    driver = worker.driver("retry_fail")
    driver.open()
    outcome = _in_thread(lambda: driver.run("doomed", delivery_id="d1", reply=True))
    _until(lambda: (worker.root / "retried").exists())
    assert outcome == []
    (worker.root / "release").touch()
    _until(lambda: outcome)
    kind, error = outcome[0]
    assert kind == "error" and isinstance(error, claude.ClaudeTaskError)
    assert error.reason == "error:overloaded_error" and error.detail == "API Error: 502 Bad gateway"
    assert _idle(driver)["reason"] == "idle"  # the turn ended, not the session: it takes the next task
    with pytest.raises(claude.ClaudeTaskError, match="error:overloaded_error"):
        driver.run("next", delivery_id="d2", reply=True)
    assert _inbox(worker) == ["doomed", "next"]


def test_late_answer_of_a_cancelled_turn_never_settles_another_task(worker):
    """An interrupt is acknowledged, yet the turn's answer still arrives: it belongs to the
    cancelled task alone and is dropped there, never taken by the task that follows."""
    driver = worker.driver("late_answer")
    driver.open()
    outcome = _in_thread(lambda: driver.run("first", delivery_id="d1", reply=True))
    _until(lambda: driver.probe()["reason"] == "task_in_flight")
    driver.cancel()
    _until(lambda: outcome)
    kind, error = outcome[0]
    assert kind == "error" and isinstance(error, claude.ClaudeTaskError) and error.reason == "cancelled"
    following = _in_thread(lambda: driver.run("second", delivery_id="d2", reply=True))
    _until(lambda: driver.probe()["reason"] == "task_in_flight")
    (worker.root / "release").touch()  # the first turn's answer arrives while the second is in flight
    _until(lambda: following)
    assert following == [("ok", "FAKE:second")]
    assert _idle(driver)["reason"] == "idle"
    assert _inbox(worker) == ["first", "second"]


def test_background_tasks_block_idle(worker):
    driver = worker.driver("background")
    driver.open()
    probe = driver.probe()
    assert probe["idle"] is False and probe["reason"] == "background_pending"


def test_run_rejects_unusable_input(worker):
    driver = worker.driver()
    driver.open()
    for body, delivery_id, reply in (("", "d1", True), ("   ", "d1", True), ("hi", "", True), ("hi", "d1", "yes")):
        with pytest.raises(ValueError):
            driver.run(body, delivery_id=delivery_id, reply=reply)
    assert _idle(driver)["reason"] == "idle"


# -- transcript digest ------------------------------------------------------

def test_digest_tracks_chain_linked_history_and_skips_startup_markers(tmp_path):
    path = tmp_path / "session.jsonl"
    sid = "11111111-1111-4111-8111-111111111111"

    def append(**record):
        with open(path, "ab") as stream:
            stream.write(json.dumps(dict({"sessionId": sid}, **record)).encode() + b"\n")

    def digest():
        return claude._History(str(path), sid).refresh()

    assert (digest().revision, digest().records) == (hashlib.sha256(b"").hexdigest(), 0)
    append(type="user", uuid="u1", parentUuid=None, message={"role": "user", "content": "hi"})
    first = digest()
    assert first.records == 1 and first.leaf == "u1"
    for marker in ("mode", "api-request-route", "cost-state", "queue-operation", "last-prompt"):
        append(type=marker)
    assert (digest().revision, digest().records) == (first.revision, 1)
    append(type="attachment", uuid="a1", parentUuid="u1", attachment={"type": "hook_additional_context"})
    grown = digest()
    assert grown.revision != first.revision and grown.leaf == "a1"
    append(type="system", uuid="s1", parentUuid="a1", subtype="compact_boundary")
    assert digest().revision != grown.revision

    with open(path, "ab") as stream:
        stream.write(b'{"type":"assistant","uuid":"x1","parentU')
    torn = digest()
    assert torn.writing is True and torn.records == 3
    with open(path, "ab") as stream:
        stream.write(b'uid":"a1","message":{}}\n')
    assert digest().records == 4

    append(type="user", uuid="u9", parentUuid=None, sessionId="22222222-2222-4222-8222-222222222222")
    with pytest.raises(claude.ClaudeProtocolError, match="claude_transcript_foreign_record"):
        digest()


# -- installed CLI ----------------------------------------------------------

SMOKE_DIR = os.path.dirname(os.path.abspath(__file__))


def missing_transcript_smoke():
    """The residency smoke with a missing-transcript refusal between the worker's
    resumed turn and the daemon restart."""
    import residency_smoke

    class MissingTranscript(residency_smoke.Residency):
        def restart(self):
            self.missing_transcript()
            super().restart()

        def missing_transcript(self):
            """Only the synthetic transcript is removed: a checkpoint without its
            native history claims nothing and starts no blank session."""
            worker, loop = self.workers[self.target], self.loop
            before = len(loop.history(self.target, 'task'))
            token = uuid.uuid4().hex
            loop.expect(self.target, token)
            saved = json.loads(worker.path.read_text())
            transcript = Path(saved['checkpoint']['session_path'])
            assert transcript.is_file() and transcript.resolve().is_relative_to(self.root.resolve()), \
                'the checkpoint does not name the synthetic transcript'
            kept = transcript.read_bytes()
            transcript.unlink()
            try:
                self.ask(token)
                dispatcher = self.app.dispatcher
                self.wait('missing transcript refused', lambda: dispatcher._residency.observation_for(
                    self.target).get('reason') == 'activation_failed', timeout=10)
                job = dispatcher.latest_for_agent(self.target)
                assert job.request.body == token and job.status.value in ('accepted', 'queued'), \
                    'a refused task was claimed'
                assert len(loop.history(self.target, 'task')) == before and not self.children(self.target), \
                    'a refused task reached the model'
                self.client.cancel(job.job_id)
                assert dispatcher.get(job.job_id).status.value == 'cancelled'
                assert not transcript.exists(), 'a blank session replaced the missing history'
            finally:
                transcript.write_bytes(kept)
            self.stage('missing transcript refused without a native request')

    return MissingTranscript


def _isolated() -> bool:
    """PID 1 of a PID namespace whose only network interface is the loopback."""
    interfaces = [line.split(':')[0].strip() for line in Path('/proc/net/dev').read_text().splitlines()[2:]]
    return os.getpid() == 1 and all(name == 'lo' for name in interfaces)


@pytest.mark.skipif(not os.environ.get('CCB_CLAUDE_RESIDENCY_SMOKE'),
                    reason='opt-in: the real Claude worker through the residency smoke')
@pytest.mark.skipif(not _isolated(), reason='requires pytest as PID 1 of a PID and network namespace: '
                    'unshare -Urnpf --mount-proc env -i PATH="$PATH" CCB_CLAUDE_RESIDENCY_SMOKE=1 <python> -m pytest ...')
def test_claude_real_hibernate_resume_and_missing_transcript(tmp_path, monkeypatch):
    """Real resume through the smoke's own launch: the Claude worker takes a task,
    hibernates, resumes with the earlier token still in the model context, refuses
    a checkpoint whose transcript is gone, then survives a daemon restart.

    The smoke runs in this process, which must already be the isolated namespace
    it requires, with the Claude worker as the target and ``--quick``.  No
    environment or launch path is built here.  The smoke replaces the process
    environment and cwd, so both are restored afterwards.
    """
    # The suite's autouse provider stubs shadow the real CLI the smoke must run.
    monkeypatch.setenv('PATH', os.environ['PATH'].removeprefix(str(tmp_path / '.stub-bin') + os.pathsep))
    sys.path.insert(0, SMOKE_DIR)
    import residency_smoke

    argv, environ, cwd = sys.argv, dict(os.environ), os.getcwd()
    sys.argv = ['residency_smoke.py', '--alpha', 'pi', '--beta', 'claude', '--quick']
    try:
        residency_smoke.main(missing_transcript_smoke())
    finally:
        sys.argv = argv
        os.environ.clear()
        os.environ.update(environ)
        os.chdir(cwd)
