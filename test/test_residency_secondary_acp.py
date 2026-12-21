"""Shared ACP stdio transport against a scripted JSON-RPC stand-in.

The stand-in speaks the protocol habits the transport relies on: ``initialize``
is the first request, responses echo ``id``, notifications carry none, an
agent may send requests to the client, and stdin EOF ends the process.
"""
from __future__ import annotations

import json
import os
import time
import sys

import pytest

from provider_backends.residency import _acp

_FAKE = r'''
import json, os, sys, threading, time
modes = set(os.environ.get("FAKE_MODE", "").split(","))
out = threading.Lock()
received = []

def send(message):
    with out:
        sys.stdout.write(json.dumps(message) + "\n")
        sys.stdout.flush()

def answer(request):
    method = request.get("method")
    if method == "slow":
        time.sleep(float(request["params"]["seconds"]))
        result = {"done": True}
    elif method == "refuse":
        return send({"jsonrpc": "2.0", "id": request["id"], "error": {"code": -32000, "message": "auth required"}})
    elif method == "bad":
        return send({"jsonrpc": "2.0", "id": request["id"], "result": []})
    elif method == "note":
        send({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": "s", "update": {"sessionUpdate": "agent_message_chunk"}}})
        result = {}
    elif method == "ask":
        for kind in ("session/request_permission", "cursor/ask_question"):
            send({"jsonrpc": "2.0", "id": "q-" + kind, "method": kind, "params": {"sessionId": "s", "toolCall": {"toolCallId": "t"}}})
        time.sleep(0.3)
        result = {"answers": list(received)}
    elif method == "garbage":
        sys.stdout.write("not json\n")
        sys.stdout.flush()
        time.sleep(30)
        return
    elif method == "oversize":
        sys.stdout.write("x" * (70 * 1024 * 1024) + "\n")
        sys.stdout.flush()
        time.sleep(30)
        return
    elif method == "exit":
        os._exit(3)
    elif method == "ignore":
        return
    elif method == "initialize":
        result = {"protocolVersion": 1, "agentCapabilities": {"loadSession": True}}
    else:
        result = {"echo": request.get("params")}
    send({"jsonrpc": "2.0", "id": request["id"], "result": result})

def read():
    for line in sys.stdin:
        message = json.loads(line)
        if "method" in message:
            if "id" in message:
                threading.Thread(target=answer, args=(message,), daemon=True).start()
        else:
            received.append(message)
    if "ignore_eof" not in modes:
        os._exit(0)

threading.Thread(target=read, daemon=True).start()
threading.Timer(30, lambda: os._exit(0)).start()  # bound: a hung test ends with the child's exit
while True:
    time.sleep(60)
'''


def _transport(tmp_path, modes="", hook=None):
    script = tmp_path / "fake-agent"
    script.write_text("#!" + sys.executable + "\n" + _FAKE)
    script.chmod(0o755)
    return _acp.Transport("fake", [str(script)], cwd=str(tmp_path), env={"FAKE_MODE": modes}, on_notification=hook or (lambda *_: None))


def test_start_runs_initialize_and_request_returns_the_result_object(tmp_path):
    transport = _transport(tmp_path)
    assert transport.start() == {"protocolVersion": 1, "agentCapabilities": {"loadSession": True}}
    assert transport.request("echo", {"a": 1}, 5) == {"echo": {"a": 1}}
    assert transport.require() is transport and transport.live
    transport.close()
    assert not transport.live


def test_request_timeout_and_refusal_are_provider_codes(tmp_path):
    transport = _transport(tmp_path)
    transport.start()
    with pytest.raises(TimeoutError, match="^fake_residency_slow_timeout$"):
        transport.request("slow", {"seconds": 5}, 0.3)
    with pytest.raises(_acp.Refused, match="^fake_residency_refuse_rejected$") as refused:
        transport.request("refuse", {}, 5)
    assert refused.value.rpc == -32000
    with pytest.raises(RuntimeError, match="^fake_residency_protocol_invalid$"):
        transport.request("bad", {}, 5)
    transport.close()


def test_agent_requests_are_refused_without_approving(tmp_path):
    transport = _transport(tmp_path)
    transport.start()
    answers = transport.request("ask", {}, 10)["answers"]
    assert next(a for a in answers if a["id"] == "q-session/request_permission")["result"] == {"outcome": {"outcome": "cancelled"}}
    assert next(a for a in answers if a["id"] == "q-cursor/ask_question")["error"]["code"] == -32601
    with transport.lock:
        assert transport.dialogs == 0
    transport.close()


def test_notifications_reach_the_adapter_under_the_lock(tmp_path):
    seen = []
    transport = _transport(tmp_path, hook=lambda method, params: seen.append((method, params, transport.lock._is_owned())))
    transport.start()
    transport.request("note", {}, 5)
    deadline = time.monotonic() + 5
    while not seen and time.monotonic() < deadline:
        time.sleep(0.01)
    assert seen and seen[0][0] == "session/update" and seen[0][2] is True
    transport.close()


def test_child_exit_and_broken_streams_fail_every_waiter(tmp_path):
    transport = _transport(tmp_path)
    transport.start()
    with pytest.raises(RuntimeError, match="^fake_residency_child_exited$"):
        transport.request("exit", {}, 10)
    with pytest.raises(RuntimeError):
        transport.request("echo", {}, 5)
    transport.close()
    broken = _transport(tmp_path)
    broken.start()
    with pytest.raises(RuntimeError, match="^fake_residency_protocol_invalid$"):
        broken.request("garbage", {}, 10)
    broken.close()
    oversize = _transport(tmp_path)
    oversize.start()
    with pytest.raises(RuntimeError, match="^fake_residency_protocol_invalid$"):
        oversize.request("oversize", {}, 20)
    oversize.close()


def test_close_is_cooperative_and_destroy_signals_only_the_owned_child(tmp_path):
    transport = _transport(tmp_path, "ignore_eof")
    transport.start()
    pid = transport.pid
    with pytest.raises(TimeoutError, match="^fake_residency_close_unconfirmed$"):
        transport.close()
    os.kill(pid, 0)  # still running: nothing was signalled to hibernate
    transport.destroy()
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            break
        time.sleep(0.02)
    else:
        raise AssertionError("child survived destroy")


@pytest.mark.parametrize("change", ["home", "keys", "provider", "env"])
def test_launch_refuses_options_that_do_not_describe_one_private_worker(tmp_path, change):
    options = {"provider": "fake", "actor": "a1", "cwd": str(tmp_path), "home": str(tmp_path), "state_dir": str(tmp_path),
               "argv": ["x"], "env": {}}
    if change == "home":
        options["env"] = {"HOME": "/elsewhere"}
    elif change == "keys":
        options.pop("actor")
    elif change == "provider":
        options["provider"] = "other"
    else:
        options["env"] = {"A": None}
    with pytest.raises(ValueError):
        _acp.launch(options, "fake")


def test_launch_pins_the_private_home():
    import tempfile
    with tempfile.TemporaryDirectory() as directory:
        options = {"provider": "fake", "actor": "a1", "cwd": directory, "home": directory, "state_dir": directory,
                   "argv": ["x"], "env": {"HOME": directory, "A": "1"}}
        assert _acp.launch(options, "fake") == (directory, {"HOME": directory, "A": "1"})
