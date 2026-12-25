from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess

import pytest

from provider_backends.omp import launcher as omp_launcher
from provider_backends.pi import launcher as pi_launcher




@pytest.mark.skipif(shutil.which("bun") is None, reason="Bun is required for extension event replay")
@pytest.mark.parametrize("provider", ["pi", "omp"])
def test_extension_replays_model_control_new_turn_and_session_switch(tmp_path: Path, provider: str) -> None:
    extension = tmp_path / "extension.ts"
    harness = tmp_path / "harness.ts"
    events = tmp_path / "events.jsonl"
    dispatches = tmp_path / "dispatch.jsonl"
    source = pi_launcher._PI_COMPLETION_EXTENSION_SOURCE if provider == "pi" else omp_launcher._omp_completion_extension_source()
    extension.write_text(source, encoding="utf-8")
    harness.write_text(
        r'''
import extension from "./extension.ts";
import { appendFileSync, readFileSync } from "node:fs";
import { createHash } from "node:crypto";

const handlers = new Map<string, Array<Function>>();
const pi = {
  on(name: string, handler: Function) {
    const values = handlers.get(name) || [];
    values.push(handler);
    handlers.set(name, values);
  },
};
extension(pi);
const context = {
  sessionManager: {
    getSessionId: () => "native-session",
    getSessionFile: () => "/tmp/native-session.jsonl",
  },
};
async function emit(name: string, event: any = {}, ctx: any = context) {
  for (const handler of handlers.get(name) || []) await handler(event, ctx);
}
function rows() {
  const value = readFileSync(process.env.CCB_TEST_COMPLETION_EVENTS!, "utf8");
  return value.split(/\r?\n/).filter(Boolean).map((line) => JSON.parse(line));
}
function dispatch(reqId: string, prompt: string) {
  const runtime = rows()[0].runtime_instance_id;
  appendFileSync(process.env.CCB_TEST_DISPATCH_EVENTS!, JSON.stringify({
    schema_version: 1,
    actor: process.env.CCB_CALLER_ACTOR,
    launch_session_id: process.env.CCB_SESSION_ID,
    runtime_instance_id: runtime,
    req_id: reqId,
    dispatch_id: "dispatch-" + reqId,
    prompt_sha256: createHash("sha256").update(prompt, "utf8").digest("hex"),
  }) + "\n");
}
async function start(reqId: string) {
  const prompt = "CCB_REQ_ID: " + reqId + "\nperform task";
  dispatch(reqId, prompt);
  await emit("input", { text: prompt, source: "interactive" });
  await emit("before_agent_start", { prompt, images: [], systemPrompt: [] });
  await emit("agent_start");
}
const parentContext = context;
const subagentContext = {
  sessionManager: {
    getSessionId: () => "subagent-session",
    getSessionFile: () => "/tmp/subagent-session.jsonl",
  },
};

await emit("session_start", {}, parentContext);
// An anchor-shaped prompt with no dispatch is reported unbound: never bound, never silent.
await emit("input", { text: "CCB_REQ_ID: job_unbound\nhello", source: "interactive" });
await emit("before_agent_start", { prompt: "CCB_REQ_ID: job_unbound\nhello", images: [], systemPrompt: [] });
const unbound = rows().findLast((row) => row.type === "request_start");
if (unbound?.req_id !== "" || unbound.anchor_req_id !== "job_unbound" || unbound.dispatch_matched !== false) {
  throw new Error("an anchor-shaped prompt without a dispatch was not reported unbound");
}
await start("job_model");
await emit("input", { text: "/model", source: "interactive" });
if (rows().some((row) => row.type === "request_superseded" && row.req_id === "job_model")) {
  throw new Error("/model superseded the active request");
}
if (process.env.CCB_TEST_PROVIDER === "omp") await emit("agent_end", { messages: [], willContinue: false }, parentContext);
else await emit("agent_settled", {}, parentContext);
const settled = rows().findLast((row) => row.type === "agent_settled");
if (settled?.req_id !== "job_model") throw new Error("/model lost request attribution");

await start("job_subagent");
await emit("before_agent_start", { prompt: "subagent delegated review", images: [], systemPrompt: [] }, subagentContext);
await emit("agent_start", {}, subagentContext);
await emit("agent_end", { messages: [{ role: "assistant", content: "subagent done" }] }, subagentContext);
if (process.env.CCB_TEST_PROVIDER === "omp") await emit("agent_end", { messages: [{ role: "assistant", content: "parent done" }], willContinue: false }, parentContext);
else {
  await emit("agent_end", { messages: [{ role: "assistant", content: "parent done" }] }, parentContext);
  await emit("agent_settled", {}, parentContext);
}
const subRows = rows().filter((row) => row.type === "request_superseded" && row.req_id === "job_subagent");
if (subRows.length > 0) throw new Error("subagent turn superseded the parent request");
const subSettled = rows().findLast((row) => row.type === "agent_settled");
if (subSettled?.req_id !== "job_subagent") throw new Error("parent request lost attribution after subagent turns");
if (process.env.CCB_TEST_PROVIDER === "omp") {
  // OMP folds settle into agent_end; verify the parent agent_end text directly.
  const parentEnd = rows().findLast((row) => row.type === "agent_end" && row.req_id === "job_subagent");
  if (String(parentEnd?.assistant?.text || "") !== "parent done") throw new Error("subagent output leaked into the parent reply");
} else if (String(subSettled?.assistant?.text || "") !== "parent done") throw new Error("subagent output leaked into the parent reply");

await start("job_human");
await emit("input", { text: "human follow-up", source: "interactive" });
await emit("before_agent_start", { prompt: "human follow-up", images: [], systemPrompt: [] });
const human = rows().findLast((row) => row.type === "request_superseded");
if (human?.req_id !== "job_human" || human?.superseded_by !== "unmanaged_agent_turn") {
  throw new Error("actual unmanaged agent turn did not supersede the request");
}

await start("job_switch");
const replacementContext = {
  sessionManager: {
    getSessionId: () => "replacement-session",
    getSessionFile: () => "/tmp/replacement-session.jsonl",
  },
};
await emit("session_switch", {
  reason: "new", previousSessionFile: "/tmp/native-session.jsonl",
}, replacementContext);
const switched = rows().findLast((row) => row.type === "request_superseded");
if (switched?.req_id !== "job_switch" || switched?.superseded_by !== "session_switch:new") {
  throw new Error("session switch did not supersede the request");
}
''',
        encoding="utf-8",
    )
    env = dict(os.environ)
    env.pop("CCB_OMP_WORKER_NONCE", None)  # an ordinary launch: the worker contract has its own test
    env.update(
        CCB_PI_COMPLETION_EVENTS=str(events),
        CCB_PI_DISPATCH_EVENTS=str(dispatches),
        CCB_OMP_COMPLETION_EVENTS=str(events),
        CCB_OMP_DISPATCH_EVENTS=str(dispatches),
        CCB_OMP_COMPOSER_SOCKET="",
        CCB_TEST_COMPLETION_EVENTS=str(events),
        CCB_TEST_DISPATCH_EVENTS=str(dispatches),
        CCB_TEST_PROVIDER=provider,
        CCB_CALLER_ACTOR="demo",
        CCB_SESSION_ID="ccb-test-session",
    )
    completed = subprocess.run(
        [shutil.which("bun") or "bun", str(harness)],
        cwd=tmp_path,
        env=env,
        text=True,
        capture_output=True,
        timeout=30,
        check=False,
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr
    parsed = [json.loads(line) for line in events.read_text(encoding="utf-8").splitlines()]
    assert not any(
        row.get("type") == "request_superseded" and row.get("req_id") == "job_model"
        for row in parsed
    )
    assert any(
        row.get("type") == "request_start" and row.get("req_id") == ""
        and row.get("anchor_req_id") == "job_unbound" and row.get("dispatch_matched") is False
        for row in parsed
    )


_WORKER_KEYBOARD_TURN = r'''
import extension from "./extension.ts";
import { appendFileSync, readFileSync } from "node:fs";
import { createHash } from "node:crypto";

const handlers = new Map<string, Array<Function>>();
extension({
  on(name: string, handler: Function) {
    const values = handlers.get(name) || [];
    values.push(handler);
    handlers.set(name, values);
  },
});
const context = {
  sessionManager: {
    getSessionId: () => "native-session",
    getSessionFile: () => "/tmp/native-session.jsonl",
  },
};
async function emit(name: string, event: any = {}, ctx: any = context) {
  for (const handler of handlers.get(name) || []) await handler(event, ctx);
}
function rows() {
  const value = readFileSync(process.env.CCB_TEST_COMPLETION_EVENTS!, "utf8");
  return value.split(/\r?\n/).filter(Boolean).map((line) => JSON.parse(line));
}
function dispatch(reqId: string, prompt: string) {
  const runtime = rows()[0].runtime_instance_id;
  appendFileSync(process.env.CCB_TEST_DISPATCH_EVENTS!, JSON.stringify({
    schema_version: 1,
    actor: process.env.CCB_CALLER_ACTOR,
    launch_session_id: process.env.CCB_SESSION_ID,
    runtime_instance_id: runtime,
    req_id: reqId,
    dispatch_id: "dispatch-" + reqId,
    prompt_sha256: createHash("sha256").update(prompt, "utf8").digest("hex"),
  }) + "\n");
}
const bindings = () => rows().filter((row) => ["request_start", "request_superseded", "binding_error"].includes(row.type));

await emit("session_start", {}, context);
// A keyboard prompt that merely repeats an anchor binds nothing and reports nobody: no
// request of CCB's is waiting on it.
await emit("input", { text: "CCB_REQ_ID: job_echo\nhello", source: "interactive" });
await emit("before_agent_start", { prompt: "CCB_REQ_ID: job_echo\nhello", images: [], systemPrompt: [] });
if (bindings().length) throw new Error("a keyboard prompt bound or reported a request");

const task = "CCB_REQ_ID: job_task\nperform task";
dispatch("job_task", task);
await emit("input", { text: task, source: "interactive" });
await emit("before_agent_start", { prompt: task, images: [], systemPrompt: [] });
await emit("agent_start");
// Control input supersedes nothing, and the task's own text announced again is still the task.
await emit("input", { text: "/model", source: "interactive" });
await emit("before_agent_start", { prompt: task, images: [], systemPrompt: [] });
if (bindings().some((row) => row.type === "request_superseded")) throw new Error("the task superseded itself");
// A keyboard turn that repeats the task's anchor is a new turn: it supersedes the task
// instead of continuing it, and settles as nobody's request.
const echo = "CCB_REQ_ID: job_task\nand this too?";
await emit("input", { text: echo, source: "interactive" });
await emit("before_agent_start", { prompt: echo, images: [], systemPrompt: [] });
const superseded = bindings().findLast((row) => row.type === "request_superseded");
if (superseded?.req_id !== "job_task" || superseded.superseded_by !== "unmanaged_agent_turn") {
  throw new Error("a keyboard turn repeating the anchor continued the task");
}
await emit("agent_end", { messages: [{ role: "assistant", content: "local answer" }] }, context);
if (rows().findLast((row) => row.type === "agent_settled")?.req_id !== "") {
  throw new Error("the keyboard turn settled as the task");
}
'''


def _replay(tmp_path: Path, harness: str, *, worker: bool = False) -> list[dict]:
    (tmp_path / "extension.ts").write_text(omp_launcher._omp_completion_extension_source(), encoding="utf-8")
    (tmp_path / "harness.ts").write_text(harness, encoding="utf-8")
    events = tmp_path / "events.jsonl"
    dispatches = tmp_path / "dispatch.jsonl"
    env = dict(os.environ)
    env.pop("CCB_OMP_WORKER_NONCE", None)
    env.update(
        CCB_OMP_COMPLETION_EVENTS=str(events),
        CCB_OMP_DISPATCH_EVENTS=str(dispatches),
        CCB_OMP_COMPOSER_SOCKET="",
        CCB_TEST_COMPLETION_EVENTS=str(events),
        CCB_TEST_DISPATCH_EVENTS=str(dispatches),
        CCB_CALLER_ACTOR="demo",
        CCB_SESSION_ID="ccb-test-session",
    )
    if worker:
        env["CCB_OMP_WORKER_NONCE"] = "n0nce-7f3a"
    completed = subprocess.run(
        [shutil.which("bun") or "bun", str(tmp_path / "harness.ts")],
        cwd=tmp_path,
        env=env,
        text=True,
        capture_output=True,
        timeout=30,
        check=False,
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr
    return [json.loads(line) for line in events.read_text(encoding="utf-8").splitlines()]


@pytest.mark.skipif(shutil.which("bun") is None, reason="Bun is required for extension event replay")
def test_worker_keyboard_prompt_repeating_an_anchor_binds_and_continues_nothing(tmp_path: Path) -> None:
    rows = _replay(tmp_path, _WORKER_KEYBOARD_TURN, worker=True)
    # Only the dispatched task is ever bound; the keyboard turn that took over superseded it.
    assert [(row["type"], row.get("req_id")) for row in rows if row["type"] == "request_start"] == [
        ("request_start", "job_task")
    ]
    assert [(row["req_id"], row["superseded_by"]) for row in rows if row["type"] == "request_superseded"] == [
        ("job_task", "unmanaged_agent_turn")
    ]
    assert [row.get("req_id") for row in rows if row["type"] == "agent_settled"] == [""]
    assert not any(row["type"] == "binding_error" for row in rows)
