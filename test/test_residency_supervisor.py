"""Residency supervisor: protocol, ownership and crash-window guards with a deterministic driver double."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import socket
import sys
import threading
import time
from types import ModuleType, SimpleNamespace as NS

import pytest

from provider_backends.residency import supervisor as s, transport

SIGNATURE = "b" * 64
COMMON = dict(signature=SIGNATURE, actor="alpha", launch="launch-1", generation=3, project_id="proj")

# A scripted native session.  Its "child" is a real pipe-fed process so every
# kernel identity check in the supervisor runs against the real /proc.
FAKE_DRIVER = '''
import hashlib, json, os, subprocess, sys, threading
PROVIDER = "fake"
def validate(argv):
    if not isinstance(argv, list) or not argv or argv[0] != "fake-cli":
        raise ValueError("fake argv")
class Driver:
    def __init__(self, options):
        if set(options) != {"provider", "actor", "cwd", "home", "state_dir", "argv", "env"}:
            raise ValueError("fake options")
        if options["provider"] != "fake" or options["env"].get("HOME") != options["home"]:
            raise ValueError("fake identity")
        self.behaviour = options["env"].get("FAKE_DRIVER_BEHAVIOUR", "")
        self.history = os.path.join(options["state_dir"], "fake-history.json")
        self.proc = self.session = None
        self.revision, self.durable, self.running, self.cancelled = "", False, False, False
        self.release = threading.Event()
        self.opens = []
        self.settling = False
        self.turns = 0
        self.settle_ok = threading.Event()
        self.opened = False
        self.waiting_code = None
    def _spawn(self):
        code = "import sys, time; sys.stdin.read(); " + ("time.sleep(60)" if self.behaviour == "stubborn" else "pass")
        return subprocess.Popen([sys.executable, "-c", code], stdin=subprocess.PIPE, start_new_session=True)
    def open(self, checkpoint=None):
        self.opens.append(checkpoint)
        if self.opened and self.behaviour == "single_use":
            raise ValueError("driver_already_opened")  # like Codex: one driver, one open
        self.opened = True
        self.cancelled, self.running = False, False
        self.release.set()
        if checkpoint is None:
            self.session, self.revision, self.durable = "sess-" + os.urandom(8).hex(), "", False
        else:
            with open(self.history) as stream:
                data = json.load(stream)
            if data["session_id"] != checkpoint["session_id"] or data["revision"] != checkpoint["revision"]:
                raise ValueError("fake_revision_mismatch")
            self.session, self.revision, self.durable = data["session_id"], data["revision"], True
        self.proc = self._spawn()
        if self.behaviour == "fail_open_sentence":
            raise RuntimeError("cannot start: thread 01HXYZ987 is not readable")
        if self.behaviour in ("fail_open", "stubborn"):
            raise ValueError("fake_transcript_missing")
    def probe(self):
        if self.proc is None:
            raise RuntimeError("fake driver is closed")
        unpersisted = self.behaviour == "ingress_ready" and not self.durable
        busy = self.running or self.settling
        probe = dict(session_id=self.session, revision=self.revision, idle=not busy and not unpersisted,
                     reason="task_running" if self.running else "settling" if self.settling else
                     "thread_unpersisted" if unpersisted else "idle",
                     pid=self.proc.pid)
        if unpersisted:
            probe["ingress_ready"] = True
        return probe
    def checkpoint(self):
        if not self.durable:
            raise ValueError("fake_history_not_durable")
        return {"fake_path": self.history}
    def run(self, body, *, delivery_id, reply):
        self.running = True
        try:
            if self.behaviour == "block":
                self.release.wait(10)
            if self.cancelled:
                raise RuntimeError("fake_cancelled")
            self.revision = hashlib.sha256((self.revision + body).encode()).hexdigest()
            self.durable = True
            with open(self.history, "w") as stream:
                json.dump(dict(session_id=self.session, revision=self.revision), stream)
            return "echo:" + body
        finally:
            self.running = False
            self.turns += 1
            if self.behaviour == "settle":
                self.settling = True
                threading.Thread(target=lambda: (self.settle_ok.wait(10), setattr(self, "settling", False)),
                                 daemon=True).start()
    def cancel(self):
        self.cancelled = True
        self.release.set()
    def waiting(self):
        return self.waiting_code or ""
    def close(self):
        if self.running:
            raise RuntimeError("fake busy")
        if self.proc is not None:
            if self.behaviour == "refuse_close":
                raise TimeoutError("fake refused")
            self.proc.stdin.close()
            self.proc.wait(5)
        self.proc = None
    def destroy(self):
        if self.proc is not None:
            self.proc.kill()
            self.proc.wait(5)
        self.proc = None
'''


def fake_driver(opts, behaviour=""):
    module = ModuleType("fake_driver")
    exec(FAKE_DRIVER, module.__dict__)
    return module.Driver(dict({key: opts[key] for key in s.DRIVER_KEYS},
                               env=dict(HOME=opts["home"], FAKE_DRIVER_BEHAVIOUR=behaviour)))


def wait(test, timeout=10):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = test()
        if value:
            return value
        time.sleep(0.01)
    raise TimeoutError("condition not met")


class Relay:
    """A recording stand-in for the native terminal relay; every call notes the guard's phase."""

    def __init__(self, guard=None, *, pending=False, enabled=True) -> None:
        self.calls, self.guard, self.enabled = [], guard, enabled
        self.active, self.pending, self.freeze_answer = False, pending, True

    def _note(self, name):
        phase = json.loads(self.guard.read_text())["phase"] if self.guard and self.guard.exists() else None
        self.calls.append((name, phase))

    def start(self):
        self._note("start")

    def attach(self, master_fd):
        self._note("attach")
        self.active = self.enabled  # like NativeTerminal.active, an attached child on an enabled terminal

    def publish(self):
        self._note("publish")
        self.pending = False

    def freeze(self):
        self._note("freeze")
        return self.freeze_answer

    def thaw(self):
        self._note("thaw")

    def discard_frame(self):
        self._note("discard_frame")

    def detach(self):
        self._note("detach")
        self.active = False

    def close(self):
        self._note("close")


def native_driver(driver, relay):
    """The scripted driver as the native one behaves: the child's PTY is the relay's from open to exit."""
    driver.interactive, driver.activity, driver.draft, driver.leaves = True, 0, False, None
    spawn, close, destroy, probe = driver.open, driver.close, driver.destroy, driver.probe

    def final():
        if isinstance(driver.leaves, Exception):
            raise driver.leaves
        return driver.leaves

    driver.open = lambda checkpoint=None: (spawn(checkpoint), relay.attach(7))[0]
    driver.close = lambda: (close(), relay.detach())
    driver.destroy = lambda: (destroy(), relay.detach())
    driver.probe = lambda: dict(probe(), interactive=driver.interactive, activity=driver.activity,
                                editor_busy=driver.draft)
    driver.final = final
    return driver


def build(tmp_path, behaviour="", mode="ondemand", guard=None, factory=False, pane=None, cold_if_unbound=False,
          terminal=None):
    state = tmp_path / "state"
    state.mkdir(parents=True, exist_ok=True)
    if guard is not None:
        (state / "residency-guard.json").write_text(json.dumps(guard))
    lease = tmp_path / "lease.json"
    lease.write_text(json.dumps(dict(ccbd_pid=os.getpid(), mount_state="mounted", generation=3, project_id="proj")))
    COMMON["cwd"] = str(tmp_path)
    opts = dict(provider="fake", actor="alpha", cwd=str(tmp_path), home=str(tmp_path), state_dir=str(state),
                argv=["fake-cli"], socket=str(tmp_path / "control.sock"), launch="launch-1", mode=mode,
                project_id="proj")
    if cold_if_unbound:
        opts["cold_if_unbound"] = True
    driver = fake_driver(opts, behaviour)
    if terminal is not None:
        opts["native_tui"] = True
        driver = native_driver(driver, terminal)
    sup = s.Supervisor(driver, opts, lease, SIGNATURE,
                       factory=(lambda: fake_driver(opts, behaviour)) if factory else None, pane=pane,
                       terminal=terminal)
    return NS(sup=sup, driver=sup.driver, opts=opts, lease=lease, state=state, guard=state / "residency-guard.json")


def request(op, **fields):
    return dict(COMMON, operation=op) | fields


def call(sup, req):
    """One authenticated control exchange over a real socket pair."""
    client, server = socket.socketpair()
    try:
        threading.Thread(target=transport.send, args=(client, req), daemon=True).start()
        return sup.answer(server)
    finally:
        client.close()
        server.close()


def status(made):
    return call(made.sup, request("status"))


def task(current, delivery, body="hi", reply=False, **override):
    fields = dict(runtime_instance_id=current["probe"]["runtime_instance_id"],
                  session_id=current["probe"]["session_id"], delivery_id=delivery, body=body, reply=reply)
    return request("submit", **dict(fields, **override))


def control(current, delivery, op, **override):
    fields = dict(runtime_instance_id=current["probe"]["runtime_instance_id"],
                  session_id=current["probe"]["session_id"], delivery_id=delivery)
    return request(op, **dict(fields, **override))



def completed(made, current, delivery):
    def done():
        answer = call(made.sup, control(current, delivery, "poll"))
        return answer if answer["state"] != "running" else None
    return wait(done)


def children():
    return transport.children(os.getpid())


def resident(made):
    """Open a fresh session through wake/publish and return the resident status."""
    made.sup.start()
    assert made.sup.phase == "cold"
    assert call(made.sup, request("wake", checkpoint=None))["phase"] == "waking"
    wait(lambda: made.sup.opening is False)
    current = status(made)
    assert current["phase"] == "waking" and current["checkpoint"] is None
    assert call(made.sup, request("publish", pid=current["child"], checkpoint=None))["phase"] == "resident"
    return status(made)


@pytest.fixture
def fixture(tmp_path):
    made = build(tmp_path)
    yield made
    made.sup.shutdown()
    wait(lambda: not children())


# -- entry and launch validation ---------------------------------------------------

def test_options_reject_environment_and_incomplete_launch(tmp_path):
    opts = dict(provider="fake", actor="alpha", cwd=str(tmp_path), home=str(tmp_path), state_dir=str(tmp_path),
                argv=["fake-cli"], socket=str(tmp_path / "c.sock"), launch="L", mode="auto", project_id="p")
    assert s.options(json.dumps(opts))["mode"] == "auto"
    for change in (dict(env={}), dict(mode="always"), dict(socket="relative.sock"), dict(argv=[]), dict(extra=1),
                   dict(launch=""), dict(cwd="/nonexistent-dir-for-test")):
        with pytest.raises(ValueError):
            s.options(json.dumps(dict(opts, **change)))
    with pytest.raises(ValueError):
        s.options("not json")


def test_driver_is_imported_only_for_a_supported_provider(monkeypatch):
    policy = ModuleType("provider_backends.residency.policy")
    policy.supported = lambda provider: provider == "supported"
    # ``from provider_backends.residency import policy`` resolves through the package
    # attribute once another test imported the real module, so pin both.
    monkeypatch.setattr(sys.modules["provider_backends.residency"], "policy", policy, raising=False)
    monkeypatch.setitem(sys.modules, "provider_backends.residency.policy", policy)
    with pytest.raises(ValueError, match="provider_unsupported"):
        s.load("neverimported")
    assert "provider_backends.residency.neverimported" not in sys.modules
    with pytest.raises(ValueError, match="provider_name"):
        s.load("../codex")
    with pytest.raises(ValueError, match="driver_unavailable"):  # policy alone never admits a driver
        s.load("supported")


def test_socket_binds_only_in_a_private_directory_and_replaces_a_dead_predecessor(tmp_path):
    private = tmp_path / "private"
    private.mkdir(mode=0o700)
    path = private / "control.sock"
    s.listen(path).close()  # dead predecessor: the inode stays, nobody answers
    assert path.exists()
    renewed = s.listen(path)
    try:
        with pytest.raises(ValueError, match="socket_owner_alive"):
            s.listen(path)
    finally:
        renewed.close()
    shared = tmp_path / "shared"
    shared.mkdir()
    shared.chmod(0o777)
    with pytest.raises(PermissionError):
        s.listen(shared / "control.sock")
    assert not (shared / "control.sock").exists()


# -- request authentication --------------------------------------------------------

@pytest.mark.parametrize("change, error", [(dict(actor="beta"), "denied"), (dict(launch="other"), "denied"),
    (dict(signature="c" * 64), "denied"), (dict(generation=4), "denied"), (dict(generation=True), "request_fields"),
    (dict(project_id="other"), "denied"), (dict(cwd="/"), "denied")])
def test_every_request_must_match_the_launch_binding(fixture, change, error):
    fixture.sup.start()
    assert call(fixture.sup, request("status", **change)) == {"error": error}


@pytest.mark.parametrize("req, error", [(request("restart"), "request_fields"), (request("status", extra=1),
    "request_fields"), ({k: v for k, v in request("status").items() if k != "cwd"}, "request_fields"),
    (dict(operation="status"), "request_fields"), ([1, 2], "invalid_frame")])
def test_unknown_operations_and_malformed_requests_are_refused(fixture, req, error):
    fixture.sup.start()
    assert call(fixture.sup, req) == {"error": error}


@pytest.mark.parametrize("lease", [dict(mount_state="starting"), dict(ccbd_pid=os.getpid() + 1), dict(generation="3"),
                                   [], dict(ccbd_pid=True)])
def test_only_the_mounted_daemon_is_served(fixture, lease):
    fixture.sup.start()
    fixture.lease.write_text(json.dumps(lease))
    assert call(fixture.sup, request("status")) == {"error": "denied"}


# -- phases and transitions ------------------------------------------------------------

def test_ondemand_starts_cold_and_only_wake_opens_a_session(fixture):
    fixture.sup.start()
    current = status(fixture)
    assert (current["phase"], current["child"], current["born"], current["checkpoint"]) == ("cold", None, None, None)
    assert current["probe"] == dict(session_id="", revision="", idle=False, reason="cold", pid=None,
                                    runtime_instance_id="")
    ids = dict(runtime_instance_id="", session_id="", delivery_id="d")
    for op, fields in (("publish", dict(pid=1, checkpoint=None)), ("sleep", dict(before={}, born=1, checkpoint=None)),
                       ("poll", dict(ids)), ("cancel", dict(ids)), ("ack", dict(ids))):
        answer = call(fixture.sup, request(op, **fields))
        assert answer == ({"error": "transition_denied"} if op in ("publish", "sleep")
                          else dict(state="unknown", text="", **ids))
    assert call(fixture.sup, request("submit", runtime_instance_id="", session_id="", delivery_id="d", body="x",
                                     reply=False)) == {"error": "transition_denied"}
    assert fixture.driver.opens == []
    unknown = dict(session_id="sess-x", revision="r")
    assert call(fixture.sup, request("wake", checkpoint=unknown))["phase"] == "waking"
    wait(lambda: fixture.sup.opening is False)
    assert fixture.driver.opens == [unknown]  # the daemon's checkpoint is tried; nothing fresh is opened
    rejected = status(fixture)
    assert (rejected["phase"], rejected["checkpoint"]) == ("cold", None)  # a rejected daemon checkpoint leaves no record
    assert "open_failed:" in fixture.sup.detail and not children()
    assert json.loads(fixture.guard.read_text())["session_id"] is None


def test_wake_restore_requires_publish_of_the_exact_child(fixture):
    current = resident(fixture)
    assert current["phase"] == "resident" and current["probe"]["idle"] is True
    assert current["probe"]["pid"] == current["child"]
    assert transport.process(current["child"]) == (os.getpid(), current["born"])
    assert current["probe"]["runtime_instance_id"] and current["checkpoint"] is None
    assert call(fixture.sup, request("publish", pid=current["child"], checkpoint=None)) == {"error": "transition_denied"}


def test_unpublished_restore_cannot_be_published_for_another_pid_or_before_ready(fixture):
    fixture.sup.start()
    call(fixture.sup, request("wake", checkpoint=None))
    wait(lambda: fixture.sup.opening is False)
    current = status(fixture)
    assert current["phase"] == "waking"
    assert call(fixture.sup, request("publish", pid=current["child"] + 1, checkpoint=None)) == {"error": "wrong_wake"}
    assert call(fixture.sup, request("publish", pid=current["child"], checkpoint="x")) == {"error": "checkpoint_mismatch"}
    fixture.driver.running = True  # native work still in flight
    assert call(fixture.sup, request("publish", pid=current["child"], checkpoint=None)) == {"error": "not_ready"}
    fixture.driver.running = False
    assert call(fixture.sup, request("publish", pid=current["child"], checkpoint=None))["phase"] == "resident"


def test_failed_open_leaves_no_child_behind(tmp_path):
    made = build(tmp_path / "fail_open", behaviour="fail_open", mode="auto")
    made.sup.start()
    wait(lambda: made.sup.opening is False)
    wait(lambda: not children())
    assert made.sup.phase == "cold" and made.sup.fatal is False
    made.sup.shutdown()
    stubborn = build(tmp_path / "stubborn", behaviour="stubborn", mode="auto")
    stubborn.driver.destroy = lambda: None  # even the driver cannot stop it: reported, never hidden
    stubborn.sup.start()
    wait(lambda: stubborn.sup.opening is False)
    assert stubborn.sup.fatal is True
    leaked, = children()
    os.kill(leaked, signal.SIGKILL)  # the test's own process
    wait(lambda: not children())
    stubborn.sup.shutdown()


def test_open_failure_exposes_only_a_bounded_code(tmp_path):
    made = build(tmp_path, behaviour="fail_open_sentence", mode="auto")
    made.sup.start()
    wait(lambda: made.sup.opening is False)
    current = status(made)
    assert current["detail"] == "open_failed:RuntimeError"  # the driver's text and ids stay inside
    made.sup.shutdown()


@pytest.mark.parametrize("exc, code", [
    (ValueError("claude_revision_mismatch"), "claude_revision_mismatch"),
    (RuntimeError("Codex thread history changed while hibernated"), "RuntimeError"),
    (FileNotFoundError(2, "No such file"), "FileNotFoundError.2"),
    (ValueError("01HXYZ987abc"), "ValueError"),  # a bare id is never a code
    (ValueError("sess_0123456789abcdef"), "ValueError"),
])
def test_reason_codes_never_carry_driver_text(exc, code):
    assert s._code(exc) == code


def test_numeric_driver_codes_are_safe_to_report():
    rpc = RuntimeError("codex app-server error -32600: thread 01HXYZ not found")
    rpc.code = -32600
    assert s._code(rpc) == "RuntimeError.-32600"



def test_every_later_open_gets_a_fresh_single_use_driver(tmp_path):
    made = build(tmp_path, behaviour="single_use", factory=True)
    first = resident(made)
    original = made.driver
    call(made.sup, task(first, "d1"))
    assert completed(made, first, "d1")["state"] == "completed"
    call(made.sup, control(first, "d1", "ack"))
    current = status(made)
    assert call(made.sup, request("sleep", before=current["probe"], born=current["born"],
                                  checkpoint=current["checkpoint"]))["phase"] == "hibernated"
    assert call(made.sup, request("wake", checkpoint=current["checkpoint"]))["phase"] == "waking"
    wait(lambda: made.sup.opening is False)
    again = status(made)
    assert (again["phase"], again["checkpoint"]) == ("waking", current["checkpoint"])
    assert made.sup.driver is not original and original.opened
    assert call(made.sup, request("publish", pid=again["child"], checkpoint=current["checkpoint"]))["phase"] == \
        "resident"
    made.sup.shutdown()


def test_no_fresh_driver_while_a_child_of_the_previous_one_is_left(tmp_path):
    made = build(tmp_path, behaviour="single_use", factory=True)
    first = resident(made)
    call(made.sup, task(first, "d1"))
    assert completed(made, first, "d1")["state"] == "completed"
    call(made.sup, control(first, "d1", "ack"))
    current = status(made)
    assert call(made.sup, request("sleep", before=current["probe"], born=current["born"],
                                  checkpoint=current["checkpoint"]))["phase"] == "hibernated"
    stray = subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE,
                             start_new_session=True)
    try:
        assert call(made.sup, request("wake", checkpoint=current["checkpoint"]))["phase"] == "waking"
        wait(lambda: made.sup.opening is False)
        held = status(made)
        assert (held["phase"], held["detail"]) == ("hibernated", "open_failed:driver_still_open")
    finally:
        stray.stdin.close()
        stray.wait(5)
    made.sup.fatal = False
    assert call(made.sup, request("wake", checkpoint=current["checkpoint"]))["phase"] == "waking"
    wait(lambda: made.sup.opening is False)
    assert status(made)["phase"] == "waking"
    made.sup.shutdown()


def test_status_carries_the_wait_code_only_for_a_running_task_and_only_in_its_format(tmp_path):
    made = build(tmp_path, behaviour="block")
    current = resident(made)
    made.driver.release.clear()
    made.driver.waiting_code = "opencode_residency_wait_prompt:eto:7"
    assert "waiting" not in status(made)  # nothing is running
    assert call(made.sup, task(current, "d1"))["state"] == "running"
    wait(lambda: made.driver.running)
    assert status(made)["waiting"] == "opencode_residency_wait_prompt:eto:7"
    made.driver.waiting_code = "prompt text with a payload"
    assert "waiting" not in status(made)  # anything but the exact code format stays private
    made.driver.waiting_code = "opencode_residency_wait_prompt:eto:123456"
    assert "waiting" not in status(made)
    made.driver.release.set()
    assert completed(made, current, "d1")["state"] == "completed"
    made.driver.waiting_code = "opencode_residency_wait_prompt::0"
    assert "waiting" not in status(made)  # no task is running any more
    made.sup.shutdown()

# -- tasks -------------------------------------------------------------------------------

def test_task_runs_to_native_completion_and_holds_its_result_until_ack(fixture):
    current = resident(fixture)
    running = call(fixture.sup, task(current, "d1"))
    assert running == dict(state="running", text="", session_id=current["probe"]["session_id"],
                           runtime_instance_id=current["probe"]["runtime_instance_id"], delivery_id="d1")
    done = completed(fixture, current, "d1")
    assert done["state"] == "completed" and done["text"] == "echo:hi"
    assert call(fixture.sup, control(current, "d1", "poll")) == done  # a lost poll is answered again
    assert call(fixture.sup, task(current, "d1")) == {"error": "delivery_replayed"}
    assert call(fixture.sup, control(current, "d1", "cancel"))["state"] == "completed"
    assert call(fixture.sup, control(current, "d1", "ack"))["state"] == "acked"
    assert call(fixture.sup, control(current, "d1", "ack"))["state"] == "unknown"
    assert call(fixture.sup, task(current, "d1")) == {"error": "delivery_replayed"}
    after = status(fixture)
    assert after["checkpoint"] == dict(fake_path=fixture.driver.history, session_id=current["probe"]["session_id"],
                                       revision=fixture.driver.revision)


def test_single_flight_exact_instance_and_stale_controls(tmp_path):
    made = build(tmp_path, behaviour="block")
    current = resident(made)
    made.driver.release.clear()
    assert call(made.sup, task(current, "d1"))["state"] == "running"
    wait(lambda: made.driver.running)
    assert call(made.sup, task(current, "d2")) == {"error": "task_in_flight"}
    assert call(made.sup, task(current, "d3", runtime_instance_id="old")) == {"error": "instance_mismatch"}
    made.driver.release.set()
    assert completed(made, current, "d1")["state"] == "completed"
    assert call(made.sup, task(current, "d4", session_id="other")) == {"error": "session_mismatch"}
    # An unacknowledged terminal task holds its result but never blocks the next job.
    made.driver.release.clear()
    assert call(made.sup, task(current, "d2", body="second"))["state"] == "running"
    assert call(made.sup, control(current, "d1", "ack"))["state"] == "acked"
    assert call(made.sup, control(current, "d1", "cancel"))["state"] == "unknown"
    assert call(made.sup, control(current, "d1", "poll"))["state"] == "unknown"
    stale = request("cancel", runtime_instance_id="old", session_id="s", delivery_id="d2")
    assert call(made.sup, stale) == {"error": "task_mismatch"}
    made.driver.release.set()
    assert completed(made, current, "d2")["text"] == "echo:second"
    made.sup.shutdown()


def test_cancel_is_reported_running_until_the_native_side_confirms(tmp_path):
    made = build(tmp_path, behaviour="block")
    current = resident(made)
    made.driver.release.clear()
    assert call(made.sup, task(current, "d1", reply=True))["state"] == "running"
    wait(lambda: made.driver.running)
    assert call(made.sup, control(current, "d1", "ack")) == {"error": "task_running"}
    # The answer is 'running' until the native side confirms; a driver that
    # confirms at once may already answer 'cancelled'.  It is never 'completed'.
    assert call(made.sup, control(current, "d1", "cancel"))["state"] in ("running", "cancelled")
    cancelled = completed(made, current, "d1")
    assert cancelled["state"] == "cancelled" and cancelled["text"] == ""
    assert call(made.sup, control(current, "d1", "ack"))["state"] == "acked"
    made.sup.shutdown()



def test_submit_waits_for_a_ready_native_session(fixture):
    current = resident(fixture)
    fixture.driver.running = True
    assert call(fixture.sup, task(current, "d1")) == {"error": "not_ready"}
    assert call(fixture.sup, control(current, "d1", "poll"))["state"] == "unknown"
    fixture.driver.running = False
    assert call(fixture.sup, task(current, "bad", body="   ")) == {"error": "body_invalid"}
    assert call(fixture.sup, task(current, "bad", reply="yes")) == {"error": "reply_invalid"}
    assert call(fixture.sup, task(current, "bad", body="x" * (s.BODY_LIMIT + 1))) == {"error": "body_invalid"}
    assert call(fixture.sup, request("submit", runtime_instance_id=current["probe"]["runtime_instance_id"],
                                     session_id="s", delivery_id="d d", body="x", reply=True)) == {
        "error": "delivery_id_invalid"}


def test_fresh_unpersisted_session_accepts_work_only_with_native_ingress_ready(tmp_path):
    made = build(tmp_path, behaviour="ingress_ready")
    made.sup.start()
    call(made.sup, request("wake", checkpoint=None))
    wait(lambda: made.sup.opening is False)
    current = status(made)
    assert current["phase"] == "waking" and current["probe"]["idle"] is False
    assert current["probe"]["ingress_ready"] is True and current["checkpoint"] is None
    assert call(made.sup, request("publish", pid=current["child"], checkpoint=None))["phase"] == "resident"
    current = status(made)
    assert call(made.sup, request("sleep", before=current["probe"], born=current["born"],
                                  checkpoint=None)) == {"error": "not_idle"}
    assert call(made.sup, task(current, "d1"))["state"] == "running"
    assert completed(made, current, "d1")["state"] == "completed"
    assert status(made)["probe"]["idle"] is True and status(made)["checkpoint"] is not None
    made.sup.shutdown()


def test_completed_turn_is_recorded_before_its_result_can_be_seen_or_acked(tmp_path, monkeypatch):
    made = build(tmp_path, behaviour="settle")
    monkeypatch.setattr(s, "SETTLE_S", 0.4)
    current = resident(made)
    assert call(made.sup, task(current, "d1"))["state"] == "running"
    wait(lambda: made.driver.turns == 1)  # the native turn ended; the session has not settled yet
    assert call(made.sup, control(current, "d1", "poll"))["state"] == "running"
    assert call(made.sup, control(current, "d1", "ack")) == {"error": "task_running"}
    assert json.loads(made.guard.read_text())["checkpoint"] is None
    made.driver.settle_ok.set()
    done = completed(made, current, "d1")
    assert (done["state"], done["text"]) == ("completed", "echo:hi")
    assert json.loads(made.guard.read_text())["checkpoint"]["revision"] == made.driver.revision
    made.sup.shutdown()


def test_turn_whose_revision_cannot_be_recorded_fails_closed(tmp_path, monkeypatch):
    made = build(tmp_path, behaviour="settle")
    monkeypatch.setattr(s, "SETTLE_S", 0.2)
    current = resident(made)
    assert call(made.sup, task(current, "d1"))["state"] == "running"
    done = completed(made, current, "d1")
    assert (done["state"], done["text"], done["error"]) == ("failed", "", "checkpoint_unrecorded")
    assert json.loads(made.guard.read_text())["checkpoint"] is None  # no success was exposed
    made.sup.shutdown()


# -- hibernation and restore ------------------------------------------------------------

def durable(made, current=None):
    """Complete one task so the session has a durable checkpoint."""
    current = current or resident(made)
    call(made.sup, task(current, "d1"))
    assert completed(made, current, "d1")["state"] == "completed"
    call(made.sup, control(current, "d1", "ack"))
    return status(made)


def hibernate(made, current):
    return call(made.sup, request("sleep", before=current["probe"], born=current["born"],
                                  checkpoint=current["checkpoint"]))


def test_sleep_needs_a_durable_idle_session_without_open_tasks(fixture):
    current = resident(fixture)
    assert call(fixture.sup, request("sleep", before=current["probe"], born=current["born"],
                                     checkpoint=None)) == {"error": "not_durable"}
    call(fixture.sup, task(current, "d1"))
    assert completed(fixture, current, "d1")["state"] == "completed"
    current = status(fixture)
    assert call(fixture.sup, request("sleep", before=current["probe"], born=current["born"],
                                     checkpoint=current["checkpoint"])) == {"error": "task_unacked"}
    assert call(fixture.sup, control(current, "d1", "ack"))["state"] == "acked"
    assert call(fixture.sup, request("sleep", before=current["probe"], born=current["born"] + 1,
                                     checkpoint=current["checkpoint"])) == {"error": "born_mismatch"}
    assert call(fixture.sup, request("sleep", before=dict(current["probe"], revision="stale"), born=current["born"],
                                     checkpoint=current["checkpoint"])) == {"error": "probe_changed"}
    assert call(fixture.sup, request("sleep", before=current["probe"], born=current["born"],
                                     checkpoint=dict(current["checkpoint"], revision="other"))) == {
        "error": "checkpoint_mismatch"}
    slept = hibernate(fixture, current)
    assert (slept["phase"], slept["child"], slept["born"], slept["detail"]) == ("hibernated", None, None, "")
    assert slept["checkpoint"] == current["checkpoint"]
    assert slept["probe"] == dict(session_id=current["probe"]["session_id"], revision=fixture.driver.revision,
                                  idle=False, reason="hibernated", pid=None, runtime_instance_id="")
    with pytest.raises(ProcessLookupError):
        transport.process(current["child"])
    assert not children()
    guard = json.loads(fixture.guard.read_text())
    assert guard == dict(version=1, actor="alpha", project_id="proj", signature=SIGNATURE, phase="hibernated",
                         session_id=current["probe"]["session_id"], checkpoint=current["checkpoint"], acked=["d1"])


def test_sleep_never_aborts_a_child_that_refuses_to_close(tmp_path):
    made = build(tmp_path, behaviour="refuse_close")
    current = durable(made)
    assert call(made.sup, request("sleep", before=current["probe"], born=current["born"],
                                  checkpoint=current["checkpoint"])) == {"error": "close_unconfirmed"}
    assert status(made)["phase"] == "resident"
    assert json.loads(made.guard.read_text())["phase"] == "resident"
    assert transport.process(current["child"]) == (os.getpid(), current["born"])
    made.driver.behaviour = ""
    made.sup.shutdown()


def test_wake_restores_only_the_held_checkpoint_and_publish_confirms_it(fixture):
    slept = hibernate(fixture, durable(fixture))
    checkpoint = slept["checkpoint"]
    assert call(fixture.sup, request("wake", checkpoint=None)) == {"error": "checkpoint_mismatch"}
    assert call(fixture.sup, request("wake", checkpoint=dict(checkpoint, revision="other"))) == {
        "error": "checkpoint_mismatch"}
    assert call(fixture.sup, request("sleep", before={}, born=1, checkpoint=checkpoint)) == {
        "error": "transition_denied"}
    assert call(fixture.sup, request("wake", checkpoint="x")) == {"error": "checkpoint_invalid"}
    waking = call(fixture.sup, request("wake", checkpoint=checkpoint))
    assert (waking["phase"], waking["child"], waking["born"], waking["checkpoint"]) == ("waking", None, None, checkpoint)
    assert waking["probe"] == dict(session_id=checkpoint["session_id"], revision=checkpoint["revision"], idle=False,
                                   reason="waking", pid=None, runtime_instance_id="")
    assert call(fixture.sup, request("wake", checkpoint=checkpoint)) == {"error": "transition_denied"}
    wait(lambda: fixture.sup.opening is False)
    current = status(fixture)
    assert current["phase"] == "waking" and current["checkpoint"] == checkpoint
    assert current["probe"]["session_id"] == checkpoint["session_id"]
    assert current["probe"]["runtime_instance_id"] not in ("", slept["probe"]["runtime_instance_id"])
    assert call(fixture.sup, task(current, "d2")) == {"error": "transition_denied"}
    assert call(fixture.sup, request("publish", pid=current["child"] + 1, checkpoint=checkpoint)) == {"error": "wrong_wake"}
    published = call(fixture.sup, request("publish", pid=current["child"], checkpoint=checkpoint))
    assert published["phase"] == "resident" and published["probe"]["idle"] is True
    assert fixture.driver.opens[-1] == checkpoint
    assert json.loads(fixture.guard.read_text())["phase"] == "resident"
    assert call(fixture.sup, task(current, "d2"))["state"] == "running"
    assert completed(fixture, current, "d2")["state"] == "completed"


def test_unreadable_resumed_session_is_never_ready_for_ingress(fixture):
    slept = hibernate(fixture, durable(fixture))
    call(fixture.sup, request("wake", checkpoint=slept["checkpoint"]))
    wait(lambda: fixture.sup.opening is False)
    current = status(fixture)
    assert call(fixture.sup, request("publish", pid=current["child"], checkpoint=None)) == {"error": "checkpoint_mismatch"}
    fixture.driver.running = True
    assert call(fixture.sup, request("publish", pid=current["child"], checkpoint=slept["checkpoint"])) == {
        "error": "not_ready"}
    fixture.driver.running = False
    assert call(fixture.sup, request("publish", pid=current["child"], checkpoint=slept["checkpoint"]))["phase"] == \
        "resident"


def test_child_lost_before_publish_returns_to_hibernation(fixture):
    slept = hibernate(fixture, durable(fixture))
    call(fixture.sup, request("wake", checkpoint=slept["checkpoint"]))
    wait(lambda: fixture.sup.opening is False)
    current = status(fixture)
    fixture.driver.destroy()
    fixture.sup._watch()
    assert status(fixture)["phase"] == "hibernated"
    assert status(fixture)["checkpoint"] == slept["checkpoint"]
    assert not children()


# -- the native terminal --------------------------------------------------------------------


def test_native_keyboard_opens_at_the_daemons_publish_never_before(tmp_path):
    relay = Relay(tmp_path / "state" / "residency-guard.json", pending=True)  # a draft waits from the start
    made = build(tmp_path, terminal=relay)
    made.sup.start()
    assert relay.calls == [("start", None)]  # the pane's keyboard is read before anything else
    assert call(made.sup, request("wake", checkpoint=None))["phase"] == "waking"
    wait(lambda: made.sup.opening is False)
    assert relay.calls[-1] == ("attach", "opening") and relay.active is True and relay.pending is True
    current = status(made)
    # The waiting draft is no activity: the daemon finds the restored child idle and may publish it.
    assert (current["phase"], current["probe"]["idle"], current["probe"]["activity"]) == ("waking", True, 0)
    assert call(made.sup, task(current, "d1")) == {"error": "transition_denied"}
    assert call(made.sup, request("publish", pid=current["child"], checkpoint=None))["phase"] == "resident"
    assert relay.calls[-1] == ("publish", "resident") and relay.pending is False  # once the guard binds the session
    made.sup.shutdown()
    assert [name for name, _ in relay.calls[-2:]] == ["detach", "close"] and relay.active is False


def test_native_keyboard_opens_at_a_launch_open_once_the_guard_binds(tmp_path):
    relay = Relay(tmp_path / "state" / "residency-guard.json")
    made = build(tmp_path, mode="auto", terminal=relay)
    made.sup.start()
    wait(lambda: made.sup.opening is False)
    assert made.sup.phase == "resident"
    assert relay.calls == [("start", None), ("attach", "opening"), ("publish", "resident")]
    made.sup.shutdown()


def test_a_native_child_lost_before_publish_releases_the_screen(tmp_path):
    relay = Relay()
    made = build(tmp_path, terminal=relay)
    made.sup.start()
    call(made.sup, request("wake", checkpoint=None))
    wait(lambda: made.sup.opening is False)
    made.driver.destroy()
    made.sup._watch()
    assert (status(made)["phase"], relay.active) == ("hibernated", False)  # the pane may draw again


def test_native_sleep_refuses_input_before_its_last_probe_and_thaws_every_refusal(tmp_path):
    relay = Relay()
    made = build(tmp_path, terminal=relay)
    current = durable(made)

    def sleep(probe):
        return call(made.sup, request("sleep", before=probe, born=current["born"],
                                      checkpoint=current["checkpoint"]))

    def names(count):
        return [name for name, _ in relay.calls[-count:]]

    relay.freeze_answer = False  # a key in flight, or typed just now
    assert sleep(current["probe"]) == {"error": "input_active"}
    assert names(1) == ["freeze"] and made.driver.proc is not None  # nothing was closed, nothing thawed
    relay.freeze_answer = True
    made.driver.activity += 1  # the user typed after the daemon's last status
    assert sleep(current["probe"]) == {"error": "probe_changed"}
    made.driver.draft = True  # the editor holds unsent text
    assert sleep(status(made)["probe"]) == {"error": "draft_pending"}
    assert names(2) == ["freeze", "thaw"] and made.driver.proc is not None
    made.driver.draft = False
    made.driver.behaviour = "refuse_close"
    assert sleep(status(made)["probe"]) == {"error": "close_unconfirmed"}
    assert names(2) == ["freeze", "thaw"] and (status(made)["phase"], relay.active) == ("resident", True)
    made.driver.behaviour = ""
    assert sleep(status(made)["probe"])["phase"] == "hibernated"
    assert names(2) == ["freeze", "detach"] and relay.active is False  # a closed child needs no thaw


def test_status_records_a_direct_native_turn(tmp_path):
    made = build(tmp_path, terminal=Relay())
    current = resident(made)
    assert (current["checkpoint"], current["probe"]["activity"]) == (None, 0)
    made.driver.revision, made.driver.durable, made.driver.activity = "direct-turn", True, 1
    with open(made.driver.history, "w") as stream:
        json.dump(dict(session_id=made.driver.session, revision="direct-turn"), stream)
    assert status(made)["checkpoint"] == dict(fake_path=made.driver.history, session_id=made.driver.session,
                                              revision="direct-turn")
    assert json.loads(made.guard.read_text())["checkpoint"]["revision"] == "direct-turn"
    made.sup.shutdown()


@pytest.mark.parametrize("field, value", [("interactive", False), ("activity", "1"), ("activity", -1),
                                          ("draft", "yes")])
def test_a_broken_native_activity_report_is_no_status(tmp_path, field, value):
    made = build(tmp_path, terminal=Relay())
    resident(made)
    setattr(made.driver, field, value)
    assert call(made.sup, request("status")) == {"error": "probe_invalid"}
    made.sup.shutdown()


def test_a_task_waits_while_the_native_editor_holds_a_draft(tmp_path):
    made = build(tmp_path, terminal=Relay())
    current = resident(made)
    made.driver.draft = True
    assert call(made.sup, task(current, "d1")) == {"error": "not_ready"}
    made.driver.draft = False
    assert call(made.sup, task(current, "d1"))["state"] == "running"
    assert completed(made, current, "d1")["state"] == "completed"
    made.sup.shutdown()


@pytest.mark.parametrize("held, leaves, phase, revision, bound, detail", [
    ("held", dict(fake_path="history", revision="r1"), "hibernated", "r1", True, ""),  # a direct turn it left on disk
    ("held", None, "hibernated", "held", True, ""),  # nothing new proven: what was held stands
    (None, None, "cold", None, False, ""),  # nothing was ever written: nothing stays bound
    ("held", ValueError("pi_history_partial"), "hibernated", "held", True, ""),
    (None, ValueError("pi_history_partial"), "blocked", None, True, "exit_unproven"),  # as a crash leaves it
    (None, dict(fake_path="history", revision=7), "blocked", None, True, "exit_unproven"),
])
def test_a_child_leaving_on_its_users_exit_sleeps_under_the_final_history(tmp_path, held, leaves, phase, revision,
                                                                          bound, detail):
    relay = Relay()
    made = build(tmp_path, terminal=relay)
    current = resident(made)
    if held:
        call(made.sup, task(current, "d1"))
        assert completed(made, current, "d1")["state"] == "completed"
    before = made.guard.read_bytes()
    made.driver.leaves = leaves
    made.driver.destroy()  # the child is gone, as after a user's own exit
    made.sup._watch()
    after = status(made)
    guard = json.loads(made.guard.read_text())
    assert (after["phase"], after["detail"], after["child"], relay.active) == (phase, detail, None, False)
    if phase == "blocked":
        assert made.guard.read_bytes() == before  # the ambiguous record is left exactly as it is
        assert call(made.sup, request("wake", checkpoint=None)) == {"error": "transition_denied"}
        return
    assert guard["phase"] == ("hibernated" if revision else "opening") and (guard["session_id"] is not None) is bound
    expected = dict(r1="r1", held=made.driver.revision).get(revision)
    assert (guard["checkpoint"] or {}).get("revision") == expected and after["checkpoint"] == guard["checkpoint"]
    made.sup.shutdown()
    assert not children()


@pytest.mark.parametrize("leaves, revision", [(dict(fake_path="history", revision="later-turn"), "later-turn"),
                                             (None, "held"), (ValueError("pi_history_partial"), "held")])
def test_shutdown_keeps_the_last_history_the_native_child_proves(tmp_path, leaves, revision):
    made = build(tmp_path, terminal=Relay())
    durable(made)
    made.driver.activity = 1  # a direct turn ran that no status has seen
    made.driver.leaves = leaves
    made.sup.shutdown()
    guard = json.loads(made.guard.read_text())
    assert guard["phase"] == "resident" and guard["checkpoint"]["revision"] == (
        "later-turn" if revision == "later-turn" else made.driver.revision)
    assert not children()


def test_a_child_lost_without_a_native_terminal_still_ends_the_supervisor(tmp_path):
    made = build(tmp_path)
    resident(made)
    made.driver.destroy()
    with pytest.raises(SystemExit):
        made.sup._watch()


def test_native_terminal_option_belongs_to_a_pi_launch_and_is_only_ever_on(tmp_path):
    opts = dict(provider="pi", actor="alpha", cwd=str(tmp_path), home=str(tmp_path), state_dir=str(tmp_path),
                argv=["pi"], socket=str(tmp_path / "c.sock"), launch="L", mode="auto", project_id="p")
    assert s.options(json.dumps(dict(opts, cold_if_unbound=True, native_tui=True))) == dict(
        opts, cold_if_unbound=True, native_tui=True)
    for change in (dict(native_tui=False), dict(native_tui=1), dict(native_tui="1"), dict(native_tui=None),
                   dict(native_tui=True, provider="claude")):
        with pytest.raises(ValueError, match="options_native_tui"):
            s.options(json.dumps(dict(opts, **change)))
    with pytest.raises(ValueError, match="options_keys"):
        s.options(json.dumps(dict(opts, native=True)))


def test_the_native_driver_is_loaded_from_pi_native_alone(monkeypatch):
    policy = ModuleType("provider_backends.residency.policy")
    policy.supported = lambda provider: provider in ("pi", "claude")
    monkeypatch.setattr(sys.modules["provider_backends.residency"], "policy", policy, raising=False)
    monkeypatch.setitem(sys.modules, "provider_backends.residency.policy", policy)
    with pytest.raises(ValueError, match="provider_not_native"):
        s.load("claude", native=True)
    name = "provider_backends.residency.pi_native"
    native = ModuleType(name)
    native.__file__ = str(Path(s.__file__).with_name("pi_native.py"))
    monkeypatch.setitem(sys.modules, name, native)
    native.Driver, native.validate = type, (lambda argv: None)
    with pytest.raises(ValueError, match="driver_interface"):  # an RPC driver is no native one
        s.load("pi", native=True)
    native.NativeDriver = type
    assert s.load("pi", native=True) is native and s.load("pi") is not native
    del native.NativeDriver
    with pytest.raises(ValueError, match="driver_interface"):
        s.load("pi", native=True)


# -- the persisted guard ------------------------------------------------------------------

def test_replacement_restores_the_recorded_session_instead_of_opening_fresh(tmp_path):
    made = build(tmp_path, mode="auto")
    made.sup.start()
    wait(lambda: made.sup.opening is False)
    current = durable(made, status(made))
    recorded = json.loads(made.guard.read_text())
    assert recorded["phase"] == "resident" and recorded["session_id"] == current["probe"]["session_id"]
    made.sup.shutdown()
    # The pane is replaced without any hibernation record: the supervisor alone
    # knows the native session and must restore exactly it.
    replaced = build(tmp_path, mode="auto")
    # A replacement daemon generation under the same launch signature changes nothing.
    replaced.lease.write_text(json.dumps(dict(ccbd_pid=os.getpid(), mount_state="mounted", generation=4,
                                              project_id="proj")))
    COMMON["generation"] = 4
    replaced.sup.start()
    wait(lambda: replaced.sup.opening is False)
    again = status(replaced)
    assert again["phase"] == "resident"
    assert again["checkpoint"] == recorded["checkpoint"]
    assert again["probe"]["session_id"] == recorded["session_id"]
    assert replaced.driver.opens == [recorded["checkpoint"]]
    replaced.sup.shutdown()
    COMMON["generation"] = 3
    ondemand = build(tmp_path, mode="ondemand")
    ondemand.sup.start()
    held = status(ondemand)
    assert held["phase"] == "hibernated" and held["checkpoint"] == recorded["checkpoint"]
    assert ondemand.driver.opens == []
    ondemand.sup.shutdown()


BOUND = dict(version=1, actor="alpha", project_id="proj", signature=SIGNATURE, phase="resident",
             session_id="sess-1", checkpoint=None, acked=[])

@pytest.mark.parametrize("guard, detail", [
    (dict(BOUND, actor="beta"), "guard_invalid"),
    (BOUND, "guard_ambiguous"),
    (dict(BOUND, phase="hibernated"), "guard_invalid"),
    (dict(BOUND, signature="c" * 64), "guard_signature"),  # the launch configuration changed
    (dict(BOUND, signature=None), "guard_invalid"),
    (dict(BOUND, version=2, session_id=None), "guard_invalid"),
    (["junk"], "guard_invalid"),
    (dict(BOUND, phase="opening", session_id=None), None),
])
def test_unprovable_or_ambiguous_history_blocks_every_open(tmp_path, guard, detail):
    made = build(tmp_path, mode="auto", guard=guard)
    made.sup.start()
    wait(lambda: made.sup.opening is False)
    current = status(made)
    if detail is None:  # a fresh open that never bound a session has no history to lose
        assert current["phase"] == "resident" and made.driver.opens == [None]
    else:
        assert (current["phase"], current["detail"]) == ("blocked", detail)
        assert call(made.sup, request("wake", checkpoint=None)) == {"error": "transition_denied"}
        assert made.driver.opens == []
    made.sup.shutdown()


def test_corrupt_guard_file_blocks(tmp_path):
    made = build(tmp_path, mode="auto")
    made.guard.write_text("{not json")
    made.sup.start()
    assert (made.sup.phase, made.sup.detail) == ("blocked", "guard_invalid")
    made.sup.shutdown()


def test_private_cold_start_is_a_flag_a_launch_only_ever_sets(tmp_path):
    opts = dict(provider="fake", actor="alpha", cwd=str(tmp_path), home=str(tmp_path), state_dir=str(tmp_path),
                argv=["fake-cli"], socket=str(tmp_path / "c.sock"), launch="L", mode="auto", project_id="p")
    assert s.options(json.dumps(opts)) == opts
    cold = dict(opts, cold_if_unbound=True)
    assert s.options(json.dumps(cold)) == cold
    for value in (False, 1, "true", None):
        with pytest.raises(ValueError, match="options_cold_if_unbound"):
            s.options(json.dumps(dict(opts, cold_if_unbound=value)))


@pytest.mark.parametrize("left", [None, dict(BOUND, phase="opening", session_id=None)],
                         ids=["never-launched", "open-never-bound"])
def test_auto_launch_that_asked_to_stay_cold_opens_nothing_until_a_wake(tmp_path, left):
    made = build(tmp_path, mode="auto", guard=left, cold_if_unbound=True)
    made.sup.start()
    current = status(made)
    assert (current["phase"], current["child"], current["checkpoint"]) == ("cold", None, None)
    assert current["probe"] == dict(session_id="", revision="", idle=False, reason="cold", pid=None,
                                    runtime_instance_id="")
    assert made.driver.opens == [] and not children() and made.guard.exists() is (left is not None)
    for op, fields in (("publish", dict(pid=1, checkpoint=None)), ("sleep", dict(before={}, born=1, checkpoint=None))):
        assert call(made.sup, request(op, **fields)) == {"error": "transition_denied"}
    assert call(made.sup, request("wake", checkpoint=None))["phase"] == "waking"
    wait(lambda: made.sup.opening is False)
    current = status(made)
    assert (current["phase"], current["checkpoint"]) == ("waking", None)
    assert call(made.sup, request("publish", pid=current["child"], checkpoint=None))["phase"] == "resident"
    assert call(made.sup, task(current, "d1"))["state"] == "running"
    assert completed(made, current, "d1")["text"] == "echo:hi"
    assert status(made)["checkpoint"]["session_id"] == current["probe"]["session_id"]
    made.sup.shutdown()
    wait(lambda: not children())


def test_staying_cold_never_replaces_a_bound_or_an_unprovable_session(tmp_path):
    bound = dict(version=1, actor="alpha", project_id="proj", signature=SIGNATURE, phase="hibernated",
                 session_id="sess-1", acked=[])
    for index, (guard, phase, detail, restored) in enumerate((
            (bound, "resident", "", True),  # the recorded session is restored at launch, as for any auto launch
            (dict(bound, phase="resident", checkpoint=None), "blocked", "guard_ambiguous", False),  # work was accepted on it
            (dict(bound, signature="c" * 64), "blocked", "guard_signature", False),  # another configuration
            (dict(bound, actor="beta"), "blocked", "guard_invalid", False),
            (dict(bound, version=2), "blocked", "guard_invalid", False),
    )):
        made = build(tmp_path / str(index), mode="auto", cold_if_unbound=True)
        history = made.state / "fake-history.json"
        history.write_text(json.dumps(dict(session_id="sess-1", revision="rev-1")))
        checkpoint = dict(session_id="sess-1", revision="rev-1", fake_path=str(history))
        made.guard.write_text(json.dumps(guard if "checkpoint" in guard else dict(guard, checkpoint=checkpoint)))
        made.sup.start()
        wait(lambda: made.sup.opening is False)
        current = status(made)
        assert (current["phase"], current["detail"]) == (phase, detail)
        assert made.driver.opens == ([checkpoint] if restored else [])
        assert call(made.sup, request("wake", checkpoint=None)) == {"error": "transition_denied"}
        if restored:
            assert current["checkpoint"] == checkpoint
        made.sup.shutdown()
    wait(lambda: not children())
    made = build(tmp_path / "corrupt", mode="auto", cold_if_unbound=True)
    made.guard.write_text("{not json")
    made.sup.start()
    assert (made.sup.phase, made.sup.detail, made.driver.opens) == ("blocked", "guard_invalid", [])
    made.sup.shutdown()


# -- the real entry point, in an isolated copy of the repository layout -----------------------

def test_entry_point_survives_a_crash_without_losing_the_native_session(tmp_path):
    lib = tmp_path / "lib" / "provider_backends" / "residency"
    lib.mkdir(parents=True)
    (lib.parent / "__init__.py").write_text("")
    for name in ("supervisor.py", "transport.py"):
        shutil.copy(Path(s.__file__).with_name(name), lib / name)
    (lib / "policy.py").write_text("def supported(provider):\n    return provider == 'fake'\n")
    (lib / "fake.py").write_text(FAKE_DRIVER)
    state = tmp_path / "state"
    state.mkdir(mode=0o700)
    lease = tmp_path / "lease.json"
    lease.write_text(json.dumps(dict(ccbd_pid=os.getpid(), mount_state="mounted", generation=1, project_id="proj")))
    opts = dict(provider="fake", actor="alpha", cwd=str(tmp_path), home=str(tmp_path), state_dir=str(state),
                argv=["fake-cli"], socket=str(state / "worker.sock"), launch="launch-1", mode="auto",
                project_id="proj")
    common = dict(signature=SIGNATURE, actor="alpha", launch="launch-1", generation=1, project_id="proj",
                  cwd=str(tmp_path))
    env = dict(PATH=os.environ.get("PATH", ""), HOME=str(tmp_path))

    def launch():
        return subprocess.Popen([sys.executable, "-I", str(lib / "supervisor.py"), str(lease), SIGNATURE,
                                 json.dumps(opts)], env=env, cwd=tmp_path, stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)

    def rpc(op, **fields):
        return transport.call(opts["socket"], dict(common, operation=op) | fields, 3)

    def eventually(test, timeout=15):
        def attempt():
            try:
                value = test()
            except (OSError, transport.Refused):
                return None
            return value
        return wait(attempt, timeout)

    def settled(predicate):
        return eventually(lambda: (lambda value: value if predicate(value) else None)(rpc("status")))

    def task(current, delivery, body):
        return rpc("submit", runtime_instance_id=current["probe"]["runtime_instance_id"],
                   session_id=current["probe"]["session_id"], delivery_id=delivery, body=body, reply=True)

    def control(current, delivery, op):
        return rpc(op, runtime_instance_id=current["probe"]["runtime_instance_id"],
                   session_id=current["probe"]["session_id"], delivery_id=delivery)

    first = launch()
    try:
        current = settled(lambda value: value["phase"] == "resident")
        assert current["checkpoint"] is None and current["probe"]["runtime_instance_id"]
        assert task(current, "d1", "first")["state"] == "running"
        assert eventually(lambda: (lambda v: v if v["state"] == "completed" else None)(control(current, "d1", "poll")))[
            "text"] == "echo:first"
        recorded = settled(lambda value: value["checkpoint"])["checkpoint"]
        assert control(current, "d1", "ack")["state"] == "acked"
        first.kill()  # the supervisor dies without any hibernation record
        first.wait()
    finally:
        if first.poll() is None:
            first.kill()
    second = launch()
    try:
        restored = settled(lambda value: value["phase"] == "resident")
        assert restored["checkpoint"] == recorded
        assert restored["probe"]["session_id"] == current["probe"]["session_id"]
        assert restored["child"] != current["child"]
        def refused(callable_, reason):
            with pytest.raises(transport.Refused) as caught:
                callable_()
            assert caught.value.reason == reason

        refused(lambda: rpc("submit", runtime_instance_id="stale", session_id=restored["probe"]["session_id"],
                            delivery_id="d2", body="x", reply=False), "instance_mismatch")
        refused(lambda: task(restored, "d1", "again"), "delivery_replayed")
        refused(lambda: rpc("status", actor="beta"), "denied")
        refused(lambda: rpc("status", signature="c" * 64), "denied")
        slept = rpc("sleep", before=restored["probe"], born=restored["born"], checkpoint=recorded)
        assert slept["phase"] == "hibernated"
        with pytest.raises(ProcessLookupError):
            transport.process(restored["child"])
        assert rpc("wake", checkpoint=recorded)["phase"] == "waking"
        woken = settled(lambda value: value["phase"] == "waking" and value["child"] is not None)
        assert rpc("publish", pid=woken["child"], checkpoint=recorded)["phase"] == "resident"
        guard = json.loads((state / "residency-guard.json").read_text())
        assert guard["acked"] == ["d1"] and guard["checkpoint"] == recorded
    finally:
        second.terminate()
        second.wait(10)
    assert not Path(opts["socket"]).exists()


def test_entry_point_launched_cold_opens_its_session_for_a_wake_and_restores_it_at_the_next_launch(tmp_path):
    lib = tmp_path / "lib" / "provider_backends" / "residency"
    lib.mkdir(parents=True)
    (lib.parent / "__init__.py").write_text("")
    for name in ("supervisor.py", "transport.py"):
        shutil.copy(Path(s.__file__).with_name(name), lib / name)
    (lib / "policy.py").write_text("def supported(provider):\n    return provider == 'fake'\n")
    (lib / "fake.py").write_text(FAKE_DRIVER)
    state = tmp_path / "state"
    state.mkdir(mode=0o700)
    lease = tmp_path / "lease.json"
    lease.write_text(json.dumps(dict(ccbd_pid=os.getpid(), mount_state="mounted", generation=1, project_id="proj")))
    opts = dict(provider="fake", actor="alpha", cwd=str(tmp_path), home=str(tmp_path), state_dir=str(state),
                argv=["fake-cli"], socket=str(state / "worker.sock"), launch="launch-1", mode="auto",
                project_id="proj", cold_if_unbound=True)
    common = dict(signature=SIGNATURE, actor="alpha", launch="launch-1", generation=1, project_id="proj",
                  cwd=str(tmp_path))
    env = dict(PATH=os.environ.get("PATH", ""), HOME=str(tmp_path))

    def launch():
        return subprocess.Popen([sys.executable, "-I", str(lib / "supervisor.py"), str(lease), SIGNATURE,
                                 json.dumps(opts)], env=env, cwd=tmp_path, stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)

    def rpc(op, **fields):
        return transport.call(opts["socket"], dict(common, operation=op) | fields, 3)

    def eventually(test, timeout=15):
        def attempt():
            try:
                value = test()
            except (OSError, transport.Refused):
                return None
            return value
        return wait(attempt, timeout)

    def settled(predicate):
        return eventually(lambda: (lambda value: value if predicate(value) else None)(rpc("status")))

    def control(current, delivery, op):
        return rpc(op, runtime_instance_id=current["probe"]["runtime_instance_id"],
                   session_id=current["probe"]["session_id"], delivery_id=delivery)

    first = launch()
    try:
        cold = settled(lambda value: value["phase"] == "cold")
        assert (cold["child"], cold["checkpoint"]) == (None, None)
        assert not (state / "residency-guard.json").exists()  # a launch that opened nothing leaves nothing behind
        assert rpc("wake", checkpoint=None)["phase"] == "waking"
        woken = settled(lambda value: value["phase"] == "waking" and value["child"] is not None)
        assert rpc("publish", pid=woken["child"], checkpoint=None)["phase"] == "resident"
        assert rpc("submit", runtime_instance_id=woken["probe"]["runtime_instance_id"],
                   session_id=woken["probe"]["session_id"], delivery_id="d1", body="first", reply=True)[
            "state"] == "running"
        done = eventually(lambda: (lambda v: v if v["state"] == "completed" else None)(control(woken, "d1", "poll")))
        assert done["text"] == "echo:first"
        recorded = settled(lambda value: value["checkpoint"])
        assert control(woken, "d1", "ack")["state"] == "acked"
        assert rpc("sleep", before=recorded["probe"], born=recorded["born"],
                   checkpoint=recorded["checkpoint"])["phase"] == "hibernated"
    finally:
        first.terminate()
        first.wait(10)
    second = launch()
    try:
        # The same launch once a session is bound: that exact session is restored, never skipped for a fresh one.
        restored = settled(lambda value: value["phase"] == "resident")
        assert (restored["checkpoint"], restored["probe"]["session_id"]) == (
            recorded["checkpoint"], woken["probe"]["session_id"])
    finally:
        second.terminate()
        second.wait(10)
    assert not Path(opts["socket"]).exists()


# -- the terminal status pane ----------------------------------------------------------------------

class Pane:
    """A recording stand-in for the shared terminal pane."""

    def __init__(self):
        self.frames, self.resets, self.lock = [], 0, threading.Lock()

    def update(self, phase, *, busy=None, saved=None, outcome=None):
        with self.lock:
            self.frames.append((phase, busy, saved, outcome))

    def reset(self):
        with self.lock:
            self.resets += 1


def test_pane_follows_the_control_loop_and_shows_only_what_the_supervisor_holds(tmp_path):
    private = tmp_path / "private"
    private.mkdir(mode=0o700)
    made = build(tmp_path / "worker", behaviour="block", pane=Pane())
    pane, path = made.sup.pane, str(private / "control.sock")
    server = s.listen(path)

    def serve():
        try:
            made.sup.serve(server)
        except SystemExit:
            pass  # ``fatal`` is how the loop is ended here

    def rpc(req):
        return transport.call(path, req, 3)

    def shown(frame):  # the loop shows a change at its next iteration, a second after a background one
        return wait(lambda: pane.frames and pane.frames[-1] == frame)

    made.sup.start()
    loop = threading.Thread(target=serve, daemon=True)
    try:
        loop.start()
        shown(("cold", False, False, None))
        assert rpc(request("wake", checkpoint=None))["phase"] == "waking"
        wait(lambda: made.sup.opening is False)
        shown(("waking", False, False, None))
        current = rpc(request("status"))
        assert rpc(request("publish", pid=current["child"], checkpoint=None))["phase"] == "resident"
        shown(("resident", False, False, None))
        made.driver.release.clear()
        assert rpc(task(current, "d1"))["state"] == "running"
        shown(("resident", True, False, None))
        made.driver.release.set()
        settled = wait(lambda: (lambda answer: answer if answer["state"] != "running" else None)(
            rpc(control(current, "d1", "poll"))))
        assert settled["state"] == "completed"
        shown(("resident", False, True, "completed"))
        assert rpc(control(current, "d1", "ack"))["state"] == "acked"
        current = rpc(request("status"))
        assert rpc(request("sleep", before=current["probe"], born=current["born"],
                           checkpoint=current["checkpoint"]))["phase"] == "hibernated"
        shown(("hibernated", False, True, "completed"))
    finally:
        made.sup.fatal = True
        loop.join(10)
        server.close()
        made.sup.shutdown()
    wait(lambda: not children())
    # Every frame that reached the terminal: a task only while one runs, the checkpoint only
    # once proven, the outcome kept after its ack, and the close seen as the quiescence.
    assert set(pane.frames) == {("cold", False, False, None), ("waking", False, False, None),
                                ("resident", False, False, None), ("resident", True, False, None),
                                ("resident", False, True, "completed"), ("quiescing", False, True, "completed"),
                                ("hibernated", False, True, "completed")}
    assert pane.frames[0] == ("cold", False, False, None)
    assert pane.frames.index(("quiescing", False, True, "completed")) < \
        pane.frames.index(("hibernated", False, True, "completed"))


def test_the_status_pane_stays_silent_while_the_native_child_owns_the_screen(tmp_path):
    pane, relay = Pane(), Relay()
    made = build(tmp_path, pane=pane, terminal=relay)
    made.sup.start()
    made.sup._refresh()
    assert (pane.frames, pane.resets) == ([], 0)  # a paired native pane stays untouched even while cold
    call(made.sup, request("wake", checkpoint=None))
    wait(lambda: made.sup.opening is False)
    made.sup._refresh()
    current = status(made)
    assert call(made.sup, request("publish", pid=current["child"], checkpoint=None))["phase"] == "resident"
    made.sup._refresh()
    assert (pane.frames, pane.resets) == ([], 0) and relay.active is True  # Pi's own screen
    current = durable(made, status(made))
    assert call(made.sup, request("sleep", before=current["probe"], born=current["born"],
                                  checkpoint=current["checkpoint"]))["phase"] == "hibernated"
    made.sup._refresh()
    made.sup._refresh()
    assert (pane.frames, pane.resets) == ([], 0)  # the last real frame stays: no reset, no placeholder
    assert call(made.sup, request("wake", checkpoint=current["checkpoint"]))["phase"] == "waking"
    made.sup._refresh()
    made.sup._refresh()
    assert (pane.frames, pane.resets) == ([], 0)  # wake preparation keeps the retained frame
    wait(lambda: made.sup.opening is False)
    made.sup._refresh()
    assert (pane.frames, pane.resets) == ([], 0)  # silence until a real child owns the screen again
    made.sup.shutdown()
    assert not children()


def test_an_unpaired_native_terminal_renders_every_phase_like_a_mailbox_worker(tmp_path):
    pane, relay = Pane(), Relay(enabled=False)
    made = build(tmp_path, pane=pane, terminal=relay)
    made.sup.start()
    made.sup._refresh()
    call(made.sup, request("wake", checkpoint=None))
    wait(lambda: made.sup.opening is False)
    made.sup._refresh()
    current = status(made)
    assert call(made.sup, request("publish", pid=current["child"], checkpoint=None))["phase"] == "resident"
    made.sup._refresh()
    current = durable(made, status(made))
    assert call(made.sup, request("sleep", before=current["probe"], born=current["born"],
                                  checkpoint=current["checkpoint"]))["phase"] == "hibernated"
    made.sup._refresh()
    assert [frame[0] for frame in pane.frames] == ["cold", "waking", "resident", "quiescing", "hibernated"]
    assert pane.resets == 0  # nothing native was ever on this terminal to lose
    made.sup.shutdown()
    assert not children()


def test_a_failed_restore_releases_the_retained_frame_and_draws_the_diagnostic(tmp_path):
    pane, relay = Pane(), Relay()
    made = build(tmp_path, behaviour="single_use", pane=pane, terminal=relay)
    made.sup.start()
    call(made.sup, request("wake", checkpoint=None))
    wait(lambda: made.sup.opening is False)
    current = status(made)
    assert call(made.sup, request("publish", pid=current["child"], checkpoint=None))["phase"] == "resident"
    made.sup._refresh()
    current = durable(made, status(made))
    assert call(made.sup, request("sleep", before=current["probe"], born=current["born"],
                                  checkpoint=current["checkpoint"]))["phase"] == "hibernated"
    made.sup._refresh()
    assert (pane.frames, pane.resets) == ([], 0)  # the frame of the confirmed sleep is the display
    assert call(made.sup, request("wake", checkpoint=current["checkpoint"]))["phase"] == "waking"
    wait(lambda: made.sup.opening is False)
    assert made.sup.detail.startswith("open_failed:")  # the driver refused a second open
    made.sup._refresh()
    assert [frame[0] for frame in pane.frames] == ["hibernated"] and pane.resets == 1  # drawn whole again
    made.sup.shutdown()
    assert not children()


def test_a_users_own_exit_keeps_the_pane_quiet_and_the_status_truthful(tmp_path):
    pane, relay = Pane(), Relay()
    made = build(tmp_path, pane=pane, terminal=relay)
    made.sup.start()
    made.sup._refresh()
    call(made.sup, request("wake", checkpoint=None))
    wait(lambda: made.sup.opening is False)
    current = status(made)
    call(made.sup, request("publish", pid=current["child"], checkpoint=None))
    made.sup._refresh()
    current = durable(made, status(made))
    made.driver.destroy()  # the user's own Pi exit: no freeze boundary, nothing retained
    made.sup._watch()
    made.sup._refresh()
    assert (made.sup.phase, made.sup.detail, relay.active) == ("hibernated", "", False)
    assert pane.frames == []  # no dashboard over the pane the child just left
    assert pane.resets == 1  # the screen the supervisor watched is really gone
    made.sup.shutdown()
    assert not children()


def test_a_blocked_guard_is_drawn_whole_on_a_paired_native_pane(tmp_path):
    pane, relay = Pane(), Relay()
    made = build(tmp_path, pane=pane, terminal=relay, guard=dict(BOUND))  # a bound session nothing proves
    made.sup.start()
    made.sup._refresh()
    assert (made.sup.phase, made.sup.detail) == ("blocked", "guard_ambiguous")
    assert [frame[0] for frame in pane.frames] == ["blocked"] and pane.resets == 0
    made.sup.shutdown()
    assert not children()


def simulated_pane(monkeypatch, tty, term, enabled, terminal=None):
    """``status_pane`` on a simulated terminal, the shared renderer replaced by a recording stub."""
    made = []
    module = ModuleType("provider_backends.residency.pane")
    module.WorkerPane = lambda **fields: made.append(fields) or NS(enabled=enabled)
    monkeypatch.setitem(sys.modules, module.__name__, module)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: tty)
    if term is None:
        monkeypatch.delenv("TERM", raising=False)
    else:
        monkeypatch.setenv("TERM", term)
    return s.status_pane(dict(actor="alpha", provider="fake", mode="ondemand"), terminal), made


@pytest.mark.parametrize("tty, term, enabled, pane, built", [
    (False, "xterm-256color", True, False, 0),  # a pipe
    (True, "DUMB", True, False, 0), (True, "", True, False, 0), (True, None, True, False, 0),  # no usable terminal
    (True, "screen-256color", True, True, 1),
    (True, "xterm", False, False, 1)])  # a terminal the renderer cannot write to
def test_status_pane_replaces_the_banner_only_on_a_real_terminal(monkeypatch, capsys, tty, term, enabled, pane,
                                                                 built):
    shown, made = simulated_pane(monkeypatch, tty, term, enabled)
    assert (shown is not None) is pane and len(made) == built
    assert made == [dict(actor="alpha", provider="fake", mode="ondemand", native=False)] * built
    assert capsys.readouterr().out == ("" if pane else "CCB residency supervisor — fake native mailbox only\n")


@pytest.mark.parametrize("native", [True, False])
def test_status_pane_shows_the_keyboard_only_for_an_enabled_native_terminal(monkeypatch, capsys, native):
    relay = NS(enabled=native)
    shown, made = simulated_pane(monkeypatch, True, "xterm", True, terminal=relay)
    assert made == [dict(actor="alpha", provider="fake", mode="ondemand", native=native)]
    assert capsys.readouterr().out == ""
    pipe, _ = simulated_pane(monkeypatch, False, "xterm", True, terminal=relay)
    assert pipe is None and capsys.readouterr().out == (
        "CCB residency supervisor — fake native mailbox + terminal\n" if native
        else "CCB residency supervisor — fake native mailbox only\n")
