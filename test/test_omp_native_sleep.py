"""Cooperative native residency (sleep) protocol of the generated OMP extension.

The real generated extension runs in Bun on a fake native surface. Every reply
below crosses the real editor socket, so the contract is the wire contract.
"""
from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess

import pytest

from provider_backends.omp import launcher as omp_launcher

pytestmark = pytest.mark.skipif(shutil.which('bun') is None, reason='requires OMP Bun runtime')

_PRELUDE = r'''
import extension from "./extension.ts";
import assert from "node:assert/strict";
import { createConnection } from "node:net";
import { createHash, randomUUID } from "node:crypto";
import { appendFileSync, readFileSync, symlinkSync, unlinkSync, writeFileSync } from "node:fs";
import { resolve } from "node:path";

const socketPath = process.env.CCB_OMP_COMPOSER_SOCKET!;
const dispatchPath = process.env.CCB_OMP_DISPATCH_EVENTS!;
const intentPath = process.env.CCB_OMP_COMPLETION_EVENTS! + ".reply-intents.jsonl";
const eventsPath = process.env.CCB_OMP_COMPLETION_EVENTS!;
const events = () => readFileSync(eventsPath, "utf8").split("\n").filter(Boolean).map((line: string) => JSON.parse(line));
const nonce = process.env.CCB_OMP_WORKER_NONCE ?? "";
const actor = process.env.CCB_CALLER_ACTOR!, launch = process.env.CCB_SESSION_ID!;
const cwd = process.cwd();
const sessionFile = resolve(cwd, "sessions", "native.jsonl");

type Entry = { id: string; parentId: string | null; type: string; customType?: string;
  content?: string; details?: any; message?: any };
type Handler = (event: any, context: any) => unknown;
const handlers = new Map<string, Handler[]>();
const sent: any[] = [];
let modelRelease: ((ok: boolean) => void) | null = null;
let model = { provider: "p", id: "m" };
const pi = {
  on(name: string, handler: Handler) { const list = handlers.get(name) ?? []; list.push(handler); handlers.set(name, list); },
  sendMessage(message: any, options: any) {
    const item: any = { message, options }; sent.push(item);
    return new Promise<void>((resolve, reject) => { item.resolve = resolve; item.reject = reject; });
  },
  getThinkingLevel: () => "off",
  setThinkingLevel: () => {},
  setModel: (target: any) => { model = target; return new Promise<boolean>(resolve => { modelRelease = resolve; }); },
};
extension(pi);

// The native surface. Every residency gate needs the explicit value it reads.
let idle: unknown = true, queued: unknown = false, draft = "", editorText = () => draft, hasUI: unknown = true;
let leaf: string | null = "leaf-1", file: unknown = sessionFile, flushHook = async () => {};
let jobs: unknown = { running: [] }, approvals: unknown = [], planReview: unknown = undefined;
let shutdownThrows = false, abortThrows = false, shutdowns = 0, aborts = 0;
const entries: Entry[] = [];
const ctx: any = {
  cwd,
  get hasUI() { return hasUI; },
  isIdle: () => idle,
  hasPendingMessages: () => queued,
  get ui() {
    return { getEditorText: () => editorText(), setEditorText: (value: string) => { draft = value; } };
  },
  sessionManager: {
    getSessionId: () => "native", getSessionFile: () => file, getLeafId: () => leaf,
    getEntries: () => entries, getEntry: () => undefined, flush: () => flushHook(),
  },
  modelRegistry: { getAvailable: () => [{ provider: "p", id: "m", name: "M" }, { provider: "p", id: "m2", name: "M2" }] },
  get model() { return model; },
  getAsyncJobSnapshot: () => jobs,
  getPendingToolApprovals: () => approvals,
  getPendingPlanReview: () => planReview,
  shutdown: () => { if (shutdownThrows) throw Error("guard window"); shutdowns++; },
  abort: () => { if (abortThrows) throw Error("abort refused"); aborts++; },
};
const emit = async (name: string, event: any = {}) => {
  for (const handler of handlers.get(name) ?? []) await handler(event, ctx);
};
const ask = (request: object, overrides: object = {}): Promise<any> => {
  const { promise, resolve, reject } = Promise.withResolvers<any>();
  const client = createConnection(socketPath);
  const chunks: Buffer[] = [];
  client.on("error", reject);
  client.setTimeout(2000, () => { client.destroy(); reject(Error("bridge timeout")); });
  client.on("connect", () => client.write(JSON.stringify({ actor, launch_session_id: launch,
    worker_nonce: nonce, ...request, ...overrides }) + "\n"));
  client.on("data", (data: Buffer) => {
    chunks.push(data);
    if (!data.includes(10)) return;
    client.destroy();
    resolve(JSON.parse(Buffer.concat(chunks).toString()));
  });
  return promise;
};
const tick = () => new Promise<void>(resolve => setTimeout(resolve, 0));
const listen = async () => {
  for (let left = 0; ; left++) {
    try { return await ask({ operation: "inspect" }); }
    catch (error) { if (left === 400) throw error; await tick(); }
  }
};
await emit("session_start");
const runtime = (await listen()).runtime_instance_id;
const binding = { runtime_instance_id: runtime, session_id: "native" };
const probe = (overrides: object = {}) => ask({ operation: "residency_probe" }, overrides);
const snapshotFields = (snapshot: any) => ({ session_id: snapshot.session_id,
  runtime_instance_id: snapshot.runtime_instance_id, leaf_id: snapshot.leaf_id,
  branch_generation: snapshot.branch_generation, activity_epoch: snapshot.activity_epoch });
// Always the live snapshot: the exit must repeat what a fresh probe reports.
const exit = async (overrides: object = {}) =>
  ask({ operation: "residency_exit", ...snapshotFields(await probe()), ...overrides });
const cancel = (request_id: unknown, overrides: object = {}) =>
  ask({ operation: "residency_cancel", ...binding, request_id }, overrides);
const persist = (index: number, disk = true) => {
  const entry: Entry = { id: "entry-" + index, parentId: leaf, type: "custom_message", ...sent[index].message };
  entries.push(entry);
  if (disk) appendFileSync(sessionFile, JSON.stringify(entry) + "\n");
  return entry;
};
// The exact dispatched prompt shape: request anchor, dispatch anchor, body.
const dispatch = (reqId: string) => {
  const dispatchId = randomUUID().replace(/-/g, "");
  const body = "CCB_REQ_ID: " + reqId + "\nCCB_DISPATCH_ID: " + dispatchId + "\nDo the work.";
  appendFileSync(dispatchPath, JSON.stringify({ schema_version: 1, type: "dispatch", dispatch_id: dispatchId,
    actor, launch_session_id: launch, runtime_instance_id: runtime, req_id: reqId,
    prompt_sha256: createHash("sha256").update(body, "utf8").digest("hex"),
    timestamp: new Date().toISOString() }) + "\n");
  return body;
};
// A persisted one-entry session: the smallest worker that may sleep.
const persisted = () => writeFileSync(sessionFile,
  JSON.stringify({ id: "leaf-1", parentId: null, type: "message" }) + "\n");
let snapshot = await probe();
'''

_DEFAULT_OFF = r'''
// A default launch registers nothing and answers as for any unknown operation.
// Only the completion template and the bridge status hooks exist.
for (const event of ["turn_start", "auto_compaction_start", "session_stop", "session_clear", "input",
  "agent_start", "tool_execution_start"]) {
  const expected = { input: 1, "agent_start": 2, tool_execution_start: 2 }[event] ?? 0;
  assert.equal((handlers.get(event) ?? []).length, expected, event);
}
for (const request of [{ operation: "residency_probe" }, { operation: "residency_exit" },
  { operation: "residency_cancel", request_id: "job" }]) {
  const reply = await ask(request, { worker_nonce: "any" });
  assert.equal(reply.state, "unknown");
  assert.equal(reply.reason, "unsupported_operation");
}
// An ordinary launch keeps the generic draft guard: its clear still empties the editor.
draft = "unsent";
assert.equal((await ask({ operation: "inspect" })).state, "nonempty");
assert.equal((await ask({ operation: "clear", ...binding })).state, "empty");
assert.equal(draft, "");
'''

_NONCE_GATE = r'''
const keys = Object.keys(snapshot).sort();
assert.deepEqual(keys, ["activity_epoch", "branch_generation", "branch_id", "ingress_ready", "leaf_id",
  "pid", "reason", "residency_version", "runtime_instance_id", "session_id", "session_path", "state"]);
assert.equal((await probe({ worker_nonce: "wrong" })).reason, "unsupported_operation");
assert.equal((await probe({ worker_nonce: undefined })).reason, "unsupported_operation");
assert.equal((await ask({ operation: "residency_exit" }, { worker_nonce: "wrong" })).reason, "unsupported_operation");
assert.equal((await ask({ operation: "residency_cancel", request_id: "job" }, { worker_nonce: "wrong" })).reason,
  "unsupported_operation");
assert.equal(shutdowns, 0); assert.equal(aborts, 0);
for (const bad of [{ actor: "other" }, { launch_session_id: "other" }]) {
  for (const request of [{ operation: "residency_probe" }, { operation: "residency_exit", ...snapshotFields(snapshot) },
    { operation: "residency_cancel", ...binding, request_id: "job" }]) {
    const reply = await ask(request, bad);
    assert.equal(reply.state, "unknown");
    assert.equal(reply.reason, "residency_binding_unavailable");
    assert.deepEqual([reply.runtime_instance_id, reply.session_id], [runtime, "native"]);
  }
}
assert.equal(shutdowns, 0); assert.equal(aborts, 0);
'''

_FRESH_WORKER = r'''
// A fresh worker owns no resumable session: blocked for sleep, admissible for
// a first task, and the path it reports is the one --resume would need.
leaf = null;
snapshot = await probe();
assert.equal(snapshot.state, "blocked");
assert.equal(snapshot.reason, "session_not_persisted");
assert.equal(snapshot.ingress_ready, true);
assert.equal(snapshot.session_path, sessionFile);
assert.equal(snapshot.leaf_id, null);
assert.equal(snapshot.pid, process.pid);
assert.equal(snapshot.runtime_instance_id, runtime);
assert.equal(snapshot.branch_generation, 1);
assert.equal(snapshot.residency_version, 1);
assert.equal(snapshot.activity_epoch, 1);

persisted();
leaf = "leaf-1";
assert.equal((await probe()).state, "idle");
assert.equal((await probe()).ingress_ready, true);

// The resume target must be an absolute regular file; only a leaf can resume.
file = "sessions/native.jsonl";
assert.equal((await probe()).session_path, sessionFile);
symlinkSync(sessionFile, resolve(cwd, "sessions", "linked.jsonl"));
file = resolve(cwd, "sessions", "linked.jsonl");
assert.equal((await probe()).reason, "session_not_persisted");
file = undefined;
snapshot = await probe();
assert.equal(snapshot.reason, "session_path_unavailable");
assert.equal(snapshot.session_path, null);
assert.equal(snapshot.ingress_ready, true);
file = sessionFile;
leaf = null;
assert.equal((await probe()).reason, "unknown_state");
assert.equal((await probe()).ingress_ready, true);
leaf = "leaf-1";
const getLeafId = ctx.sessionManager.getLeafId;
delete ctx.sessionManager.getLeafId;
assert.equal((await probe()).reason, "unknown_state");
ctx.sessionManager.getLeafId = getLeafId;
assert.equal((await probe()).state, "idle");
'''

_GATES = r'''
persisted();
assert.equal((await probe()).state, "idle");
for (const name of ["getAsyncJobSnapshot", "getPendingToolApprovals", "getPendingPlanReview"]) {
  const read = ctx[name];
  delete ctx[name];
  assert.equal((await probe()).reason, "unknown_state");
  ctx[name] = read;
}
type Gate = [string, () => void, () => void, string, boolean];
const gates: Gate[] = [
  ["streaming", () => { idle = false; }, () => { idle = true; }, "native_busy", false],
  ["streaming never reads the draft", () => { idle = false; editorText = () => { throw Error("busy draft read"); }; },
    () => { idle = true; editorText = () => draft; }, "native_busy", false],
  ["idle unknown", () => { idle = undefined; }, () => { idle = true; }, "unknown_state", false],
  ["queued messages", () => { queued = true; }, () => { queued = false; }, "pending_messages", false],
  ["queue unknown", () => { queued = undefined; }, () => { queued = false; }, "unknown_state", false],
  ["draft", () => { draft = "unsent"; }, () => { draft = ""; }, "editor_draft", false],
  ["draft unreadable", () => { editorText = () => { throw Error("busy"); }; },
    () => { editorText = () => draft; }, "unknown_state", false],
  ["draft unknown", () => { editorText = () => undefined as any; },
    () => { editorText = () => draft; }, "unknown_state", false],
  ["UI unknown", () => { hasUI = undefined; }, () => { hasUI = true; }, "unknown_state", false],
  ["no UI", () => { hasUI = false; }, () => { hasUI = true; }, "unknown_state", false],
  ["async jobs", () => { jobs = { running: [{ id: "job" }] }; }, () => { jobs = { running: [] }; }, "background_work", false],
  ["jobs unknown", () => { jobs = null; }, () => { jobs = { running: [] }; }, "unknown_state", false],
  ["tool approval", () => { approvals = [{ id: "approval" }]; }, () => { approvals = []; }, "interactive_wait", false],
  ["approvals unknown", () => { approvals = undefined; }, () => { approvals = []; }, "unknown_state", false],
  ["plan review", () => { planReview = { reviewId: "review" }; }, () => { planReview = undefined; }, "interactive_wait", false],
  ["session file removed", () => { unlinkSync(sessionFile); }, () => { writeFileSync(sessionFile, "{}\n"); },
    "session_not_persisted", true],
];
for (const [name, arrange, restore, reason, ingress] of gates) {
  arrange();
  const reply = await probe();
  assert.equal(reply.state, "blocked", name);
  assert.equal(reply.reason, reason, name);
  assert.equal(reply.ingress_ready, ingress, name);
  assert.equal("reason" in reply, true, name);
  restore();
  const restored = await probe();
  assert.equal(restored.state, "idle", name);
  assert.equal(restored.reason, undefined, name);
}

// A model change in flight is native work on the owner.
const models = await ask({ operation: "models", ...binding });
const change = { operation: "set_model", ...binding, model: { provider: "p", id: "m2" }, thinking: "off",
  expected_model: models.model, expected_thinking: models.thinking_level,
  expected_model_revision: models.model_revision, idempotency_key: "effort" };
const changing = ask(change);
await tick();
assert.equal((await probe()).reason, "model_busy");
modelRelease!(true);
await changing;
assert.equal((await probe()).state, "idle");
'''

_EVENTS = r'''
persisted();
assert.equal((await probe()).state, "idle");
let epoch = 1; // session_start moved it once
// Every input, work or branch transition moves the epoch, even when the
// worker is idle again before the next probe.
for (const event of ["before_agent_start", "session_before_tree", "session_compact", "session_stop",
  "auto_retry_start", "auto_retry_end", "tool_approval_requested", "tool_approval_resolved",
  "plan_review_requested", "plan_review_resolved"]) {
  await emit(event, {});
  epoch++;
  const reply = await probe();
  assert.equal(reply.activity_epoch, epoch, event);
  assert.equal(reply.state, "idle", event);
}
// A submitted prompt is native work in its own right. OMP reports it before it decides whether a
// turn starts, so nothing sleeps over it until the turn has started or its start has plainly
// passed without one; a rebound session forgets it with the rest of the old work.
await emit("input", { text: "/model", source: "interactive" });
epoch++;
const submitted = await probe();
assert.deepEqual([submitted.activity_epoch, submitted.state, submitted.reason, submitted.ingress_ready],
  [epoch, "blocked", "native_busy", false]);
assert.equal((await exit()).reason, "native_busy");
assert.equal(shutdowns, 0);
await emit("session_clear", {});
epoch++;
assert.equal((await probe()).state, "idle");
await emit("input", { text: "local question", source: "interactive" });
epoch++;
await emit("agent_start");
epoch++;
assert.equal((await probe()).reason, "native_busy"); // now the turn itself
await emit("agent_end", { messages: [{ role: "assistant", stopReason: "stop" }] });
epoch++;
assert.equal((await probe()).state, "idle");
await emit("input", { text: "/model", source: "interactive" });
epoch++;
assert.equal((await probe()).reason, "native_busy");
await new Promise((resolve) => setTimeout(resolve, 2100)); // a command that starts no turn is forgotten
const settled = await probe();
assert.equal(settled.state, "idle");
assert.equal(settled.activity_epoch, epoch);
// Unknown or unhooked events change nothing.
await emit("not_a_hook", {});
assert.equal((await probe()).activity_epoch, epoch);
await emit("session_tree", { newLeafId: "leaf-1", oldLeafId: "leaf-1" });
epoch++;
const rebound = await probe();
assert.equal(rebound.activity_epoch, epoch);
assert.equal(rebound.branch_generation, 2);

// Open native work blocks until its own end or a clean settle.
await emit("agent_start"); epoch++;
assert.equal((await probe()).reason, "native_busy");
await emit("tool_execution_start", { toolCallId: "call-1" }); epoch++;
assert.equal((await probe()).reason, "native_busy");
await emit("agent_end", { messages: [{ role: "assistant", stopReason: "stop" }] }); epoch++;
assert.equal((await probe()).state, "idle");
await emit("turn_start"); epoch++;
assert.equal((await probe()).reason, "native_busy");
await emit("turn_end", { message: { role: "assistant" } }); epoch++;
assert.equal((await probe()).state, "idle");
await emit("auto_compaction_start"); epoch++;
assert.equal((await probe()).reason, "background_work");
await emit("auto_compaction_end"); epoch++;
assert.equal((await probe()).state, "idle");
for (const settle of [{ willContinue: true }, { awaitingAsyncWork: true },
  { messages: [{ role: "assistant", stopReason: "toolUse" }] },
  { messages: [{ role: "assistant", stopReason: "tool_use" }] }]) {
  await emit("agent_start"); epoch++;
  await emit("tool_execution_end", { toolCallId: "unmatched" }); epoch++;
  assert.equal((await probe()).reason, "native_busy");
  await emit("agent_end", settle); epoch++;
  assert.equal((await probe()).reason, "native_busy");
  await emit("agent_end", { messages: [{ role: "assistant", stopReason: "stop" }] }); epoch++;
  assert.equal((await probe()).state, "idle");
}
// A tool without a usable id never reopens after its run settled.
await emit("agent_start"); epoch++;
await emit("tool_execution_start", {}); epoch++;
assert.equal((await probe()).reason, "native_busy");
await emit("agent_end", {}); epoch++;
assert.equal((await probe()).state, "idle");
assert.equal((await probe()).activity_epoch, epoch);
'''

_DELIVERIES = r'''
persisted();
// Every delivery admitted into the session must be receipted before sleep.
const task = { operation: "task_deliver", ...binding, delivery_id: "job-1", body: dispatch("job-1") };
assert.equal((await ask(task)).state, "pending");
assert.equal((await probe()).reason, "delivery_pending");
sent[0].resolve();
await tick();
assert.equal((await probe()).reason, "delivery_pending"); // settled promise, no native entry
const entry = persist(0, false);
assert.equal((await probe()).state, "idle"); // the probe reads the native entry
assert.equal((await exit()).reason, "delivery_unconfirmed"); // exit re-reads the flushed file
assert.equal(shutdowns, 0);
appendFileSync(sessionFile, JSON.stringify(entry));
assert.equal((await exit()).reason, "delivery_unconfirmed"); // a partial tail line is no receipt
assert.equal(shutdowns, 0);
appendFileSync(sessionFile, "\n");
assert.equal((await exit()).state, "exiting");
assert.equal(shutdowns, 1);
'''

_FAILED_DELIVERY = r'''
persisted();
const aside = { operation: "reply_deliver", ...binding, delivery_id: "reply-1", body: "aside" };
assert.equal((await ask(aside)).state, "pending");
sent[0].reject(Error("ambiguous"));
await tick();
const held = await probe();
assert.equal(held.state, "blocked");
assert.equal(held.reason, "delivery_unconfirmed");
persist(0);
assert.equal((await probe()).state, "idle");
assert.equal((await exit()).state, "exiting");
'''

_EXIT = r'''
persisted();
assert.equal((await probe()).state, "idle");
// Every snapshot field is exact: a stale or forged one never exits.
for (const field of ["session_id", "runtime_instance_id", "leaf_id", "branch_generation", "activity_epoch"]) {
  const reply = await exit({ [field]: "stale" });
  assert.equal(reply.state, "blocked", field);
  assert.equal(reply.reason, "snapshot_conflict", field);
  assert.equal(reply.ingress_ready, true, field);
}
// Activity during the flush is rechecked: nothing exits and the owner stays usable.
// A prompt submitted meanwhile is native work in its own right; an event that only
// moves the epoch conflicts with the probed snapshot.
flushHook = async () => { flushHook = async () => {}; await emit("input", { text: "late" }); };
let reply = await exit();
assert.equal(reply.reason, "native_busy");
await emit("agent_end", { messages: [] }); // the late prompt's turn ended
flushHook = async () => { flushHook = async () => {}; await emit("auto_retry_start", {}); };
reply = await exit();
assert.equal(reply.reason, "snapshot_conflict");
flushHook = async () => { throw Error("disk full"); };
reply = await exit();
assert.equal(reply.state, "blocked");
assert.equal(reply.reason, "session_flush_failed");
flushHook = async () => { idle = false; };
reply = await exit();
assert.equal(reply.reason, "native_busy");
idle = true;
flushHook = async () => {};
assert.equal(shutdowns, 0);
assert.equal((await probe()).state, "idle");
const task = { operation: "task_deliver", ...binding, delivery_id: "job-early", body: dispatch("job-early") };
assert.equal((await ask(task)).state, "pending");
sent[0].resolve();
persist(0);
assert.equal((await probe()).state, "idle");
const getShutdown = ctx.shutdown;
delete ctx.shutdown;
assert.equal((await exit()).reason, "shutdown_unavailable");
ctx.shutdown = getShutdown;

// The accepted exit: reply first, then the documented shutdown, exactly once.
const before = await probe();
const intents = readFileSync(intentPath, "utf8");
reply = await exit();
assert.equal(reply.state, "exiting");
assert.equal(reply.ingress_ready, false);
assert.equal("reason" in reply, false);
assert.deepEqual(snapshotFields(reply), snapshotFields(before));
assert.equal(reply.session_path, sessionFile);
assert.equal(reply.pid, process.pid);
assert.equal(shutdowns, 1);
assert.equal((await exit()).state, "exiting");
assert.equal((await exit()).state, "exiting");
assert.equal(shutdowns, 1);

// Nothing of CCB mutates the owner after the accepted exit; reads still answer.
assert.equal((await probe()).reason, "exit_in_progress");
assert.equal((await cancel("job-late")).reason, "exit_in_progress");
for (const request of [
  { operation: "task_deliver", ...binding, delivery_id: "job-late", body: dispatch("job-late") },
  { operation: "reply_deliver", ...binding, delivery_id: "reply-late", body: "late" }]) {
  const refused = await ask(request);
  assert.equal(refused.state, "blocked");
  assert.equal(refused.reason, "owner_exiting");
}
assert.equal(sent.length, 1);
assert.equal(readFileSync(intentPath, "utf8"), intents);
const models = await ask({ operation: "models", ...binding });
const refused = await ask({ operation: "set_model", ...binding, model: { provider: "p", id: "m2" },
  thinking: "off", expected_model: models.model, expected_thinking: models.thinking_level,
  expected_model_revision: models.model_revision, idempotency_key: "late" });
assert.equal(refused.status_code, 409);
draft = "unsent";
assert.equal((await ask({ operation: "clear", ...binding })).reason, "owner_exiting");
assert.equal(draft, "unsent");
assert.equal((await ask({ operation: "task_status", ...binding, delivery_id: "job-early" })).state, "received");
'''

_EXIT_RELEASE = r'''
persisted();
assert.equal((await probe()).state, "idle");
// A shutdown that cannot start releases the owner instead of wedging it; the
// reply is already on the socket either way.
shutdownThrows = true;
assert.equal((await exit()).state, "exiting");
assert.equal((await probe()).state, "idle");
shutdownThrows = false;
assert.equal((await exit()).state, "exiting");
assert.equal(shutdowns, 1);
assert.equal((await probe()).reason, "exit_in_progress");
'''

_EXIT_LOST_REPLY = r'''
persisted();
assert.equal((await probe()).state, "idle");
// The controller gives up while the flush is pending: the lost reply changes
// nothing, reads answer at once, and the accepted exit still completes.
let flushing = false, release!: () => void;
const held = new Promise<void>(resolve => { release = resolve; });
flushHook = () => { flushing = true; return held; };
const fields = snapshotFields(await probe());
const client = createConnection(socketPath);
client.on("error", () => {});
client.on("connect", () => client.write(JSON.stringify({ actor, launch_session_id: launch,
  worker_nonce: nonce, operation: "residency_exit", ...fields }) + "\n"));
for (let left = 0; left < 200 && !flushing; left++) await tick();
assert.equal(flushing, true);
assert.equal((await probe()).reason, "exit_in_progress");
assert.equal((await cancel("job")).reason, "exit_in_progress");
client.destroy();
release();
for (let left = 0; left < 200 && shutdowns === 0; left++) await tick();
assert.equal(shutdowns, 1);
assert.equal((await probe()).reason, "exit_in_progress");
'''

_CANCEL = r'''
const originalAbort = ctx.abort;
// An idle owner has nothing to abort; a running turn must be named exactly.
assert.equal((await cancel("job-1")).reason, "no_active_task");
idle = false;
assert.equal((await cancel("job-1")).reason, "no_active_task");
// A prompt typed at the keyboard names no task, whatever its first line says.
await emit("input", { text: "CCB_REQ_ID: job-1\nDo it", source: "interactive" });
assert.equal((await cancel("job-1")).reason, "no_active_task");
assert.equal((await cancel("job-2")).reason, "no_active_task");
for (const bad of [{ session_id: "other" }, { runtime_instance_id: "other" }]) {
  assert.equal((await cancel("job-1", bad)).reason, "binding_changed");
}
for (const bad of ["", 7, "x".repeat(81)]) {
  assert.equal((await cancel(bad)).reason, "invalid_request_id");
}
assert.equal(aborts, 0);
// Only the verified admission of a dispatched task names the turn it starts, and only a
// running turn can be aborted.
await emit("agent_end", { messages: [] }); // the keyboard turn settled
idle = true;
const task = { operation: "task_deliver", ...binding, delivery_id: "job-1", body: dispatch("job-1") };
assert.equal((await ask(task)).state, "pending");
assert.equal((await cancel("job-1")).reason, "no_active_task");
idle = false;
const cancelled = await cancel("job-1");
assert.equal(cancelled.state, "abort_requested");
assert.equal("reason" in cancelled, false);
assert.equal(cancelled.ingress_ready, false);
assert.deepEqual([cancelled.session_id, cancelled.runtime_instance_id], ["native", runtime]);
assert.equal(aborts, 1);
assert.equal((await cancel("job-1")).state, "abort_requested"); // repeated before the settle
assert.equal(aborts, 2);
abortThrows = true;
assert.equal((await cancel("job-1")).reason, "abort_failed");
abortThrows = false;
idle = undefined;
assert.equal((await cancel("job-1")).reason, "unknown_state");
idle = false;
delete ctx.abort;
assert.equal((await cancel("job-1")).reason, "abort_unavailable");
ctx.abort = originalAbort;
assert.equal(aborts, 2);
await emit("agent_end", { messages: [] }); // the aborted turn settled
assert.equal((await cancel("job-1")).reason, "no_active_task");

// A later dispatched task is named from its admission too, before any turn starts.
idle = true;
const later = { operation: "task_deliver", ...binding, delivery_id: "job-9", body: dispatch("job-9") };
assert.equal((await ask(later)).state, "pending");
idle = false;
assert.equal((await cancel("job-9")).state, "abort_requested");
assert.equal(aborts, 3);
// A rebound session abandons the tracked task.
await emit("session_switch", { reason: "new", previousSessionFile: sessionFile });
assert.equal((await cancel("job-9")).reason, "no_active_task");
assert.equal(aborts, 3);
'''

_ADMISSION = r'''
persisted();
const refused = async (request: object) => {
  const journal = () => { try { return readFileSync(intentPath, "utf8"); } catch { return ""; } };
  const intents = journal(), sentBefore = sent.length;
  const answer = await ask(request);
  assert.equal(answer.state, "blocked");
  assert.equal(answer.reason, "owner_busy_or_draft");
  assert.equal("delivery_id" in answer, false);
  assert.equal(sent.length, sentBefore);
  assert.equal(journal(), intents); // no intent: the same dispatch may be retried
};
type Gate = [string, () => unknown, () => unknown];
let changing: Promise<any> | null = null;
const gates: Gate[] = [
  ["streaming", () => { idle = false; }, () => { idle = true; }],
  ["idle unknown", () => { ctx.isIdle = () => undefined as any; }, () => { ctx.isIdle = () => idle; }],
  ["queued messages", () => { queued = true; }, () => { queued = false; }],
  ["queue unknown", () => { ctx.hasPendingMessages = () => undefined as any; },
    () => { ctx.hasPendingMessages = () => queued; }],
  ["draft", () => { draft = "human draft"; }, () => { draft = ""; }],
  ["draft unreadable", () => { editorText = () => { throw Error("busy"); }; }, () => { editorText = () => draft; }],
  ["UI unknown", () => { hasUI = undefined; }, () => { hasUI = true; }],
  ["async jobs", () => { jobs = { running: [{ id: "job" }] }; }, () => { jobs = { running: [] }; }],
  ["jobs unknown", () => { jobs = null; }, () => { jobs = { running: [] }; }],
  ["tool approval", () => { approvals = [{ id: "approval" }]; }, () => { approvals = []; }],
  ["plan review", () => { planReview = { reviewId: "review" }; }, () => { planReview = undefined; }],
  ["compaction", () => emit("auto_compaction_start"), () => emit("auto_compaction_end")],
  ["continuation", () => emit("agent_start").then(() => emit("agent_end", { willContinue: true })),
    () => emit("agent_end", { messages: [] })],
  ["input starting a turn", () => emit("input", { text: "local", source: "interactive" }),
    () => emit("agent_end", { messages: [] })],
  ["model change in flight", async () => {
    const models = await ask({ operation: "models", ...binding });
    changing = ask({ operation: "set_model", ...binding, model: { provider: "p", id: "m2" }, thinking: "off",
      expected_model: models.model, expected_thinking: models.thinking_level,
      expected_model_revision: models.model_revision, idempotency_key: "admission" });
    await tick();
  }, async () => { modelRelease!(true); await changing; }],
];
// A worker admits a task only where it would also sleep, an input still starting its turn
// included. A refusal is complete: nothing is journalled or sent, so the same dispatch is
// admitted once the owner is free.
for (const [name, arrange, restore] of gates) {
  await arrange();
  const request = { operation: "task_deliver", ...binding, delivery_id: "gate " + name, body: dispatch("gate " + name) };
  await refused(request);
  await restore();
  assert.equal((await probe()).state, "idle", name);
  assert.equal((await ask(request)).state, "pending", name);
  sent.at(-1).resolve();
  persist(sent.length - 1);
  assert.equal((await probe()).state, "idle", name);
}
'''

_DRAFT = r'''
persisted();
// The editor of a worker belongs to the person at the keyboard: the generic draft guard's
// clear must not erase it, and no reply ever carries it.
draft = "human draft";
const inspect = await ask({ operation: "inspect", ...binding });
assert.equal(inspect.state, "nonempty");
assert.equal("reason" in inspect, false);
assert.equal(JSON.stringify(inspect).includes("human draft"), false);
const cleared = await ask({ operation: "clear", ...binding });
assert.equal(cleared.state, "unknown");
assert.equal(cleared.reason, "worker_draft_protected");
assert.equal(JSON.stringify(cleared).includes("human draft"), false);
assert.equal(draft, "human draft");
// A reply is admitted beside the draft without touching it. A task is not admitted over it,
// and sleep waits for the person instead of discarding what they typed.
const aside = { operation: "reply_deliver", ...binding, delivery_id: "reply-draft", body: "aside" };
assert.equal((await ask(aside)).state, "pending");
persist(sent.length - 1);
assert.equal((await probe()).reason, "editor_draft");
assert.equal((await exit()).reason, "editor_draft");
assert.equal(shutdowns, 0);
const over = { operation: "task_deliver", ...binding, delivery_id: "job-draft", body: dispatch("job-draft") };
assert.equal((await ask(over)).reason, "owner_busy_or_draft");
assert.equal(sent.length, 1);
assert.equal(draft, "human draft");
draft = "";
assert.equal((await ask(over)).state, "pending");
'''

_ATTRIBUTION = r'''
persisted();
const bindings = () => events().filter((row) => ["request_start", "request_superseded", "binding_error", "agent_settled"].includes(row.type));
// A prompt typed at the keyboard that merely repeats a request anchor is a native turn of its
// own: it binds no request, names no task and is attributed to nobody.
const lookAlike = "CCB_REQ_ID: job-look\nand this too?";
await emit("input", { text: lookAlike, source: "interactive" });
await emit("before_agent_start", { prompt: lookAlike });
await emit("agent_start");
assert.equal((await cancel("job-look")).reason, "no_active_task");
assert.equal(aborts, 0);
await emit("agent_end", { messages: [{ role: "assistant", stopReason: "stop" }] });
assert.deepEqual(bindings().map((row) => [row.type, row.req_id]), [["agent_settled", ""]]);
assert.equal((await probe()).state, "idle");
// The task's run is bound and named by its verified admission alone: OMP starts it with the
// dispatched text itself, and announcing that text again is still the same request.
const task = { operation: "task_deliver", ...binding, delivery_id: "job-live", body: dispatch("job-live") };
assert.equal((await ask(task)).state, "pending");
sent[0].resolve();
persist(0);
idle = false;
await emit("before_agent_start", { prompt: task.body });
await emit("agent_start");
await emit("before_agent_start", { prompt: task.body });
assert.deepEqual(bindings().filter((row) => row.type === "request_superseded"), []);
assert.equal(bindings().findLast((row) => row.type === "request_start").req_id, "job-live");
assert.equal((await cancel("job-live")).state, "abort_requested");
assert.equal(aborts, 1);
// Its turn settles on a continuation. A keyboard turn that repeats the anchor then takes
// the owner over: it supersedes the task like any other local turn and is not the task's to cancel.
await emit("agent_end", { messages: [{ role: "assistant", stopReason: "stop" }], willContinue: true });
await emit("input", { text: "CCB_REQ_ID: job-live\nand this too?", source: "interactive" });
await emit("before_agent_start", { prompt: "CCB_REQ_ID: job-live\nand this too?" });
await emit("agent_start");
const superseded = bindings().findLast((row) => row.type === "request_superseded");
assert.deepEqual([superseded.req_id, superseded.superseded_by, superseded.input_source],
  ["job-live", "unmanaged_agent_turn", "before_agent_start"]);
assert.equal((await cancel("job-live")).reason, "no_active_task");
assert.equal(aborts, 1);
await emit("agent_end", { messages: [{ role: "assistant", stopReason: "stop" }] });
assert.equal(bindings().findLast((row) => row.type === "agent_settled").req_id, "");
assert.equal(bindings().filter((row) => row.type === "binding_error").length, 0);
'''


def _run(tmp_path: Path, body: str, *, nonce: str | None) -> subprocess.CompletedProcess[str]:
    (tmp_path / 'extension.ts').write_text(omp_launcher._omp_completion_extension_source(), encoding='utf-8')
    # A failure must end the process, never hang on a live bridge socket.
    (tmp_path / 'harness.ts').write_text(
        _PRELUDE + 'const main = async () => {\n' + body + '\n};\n'
        'main().then(() => process.exit(0), (error) => { console.error(error); process.exit(1); });\n',
        encoding='utf-8')
    (tmp_path / 'sessions').mkdir(exist_ok=True)
    # Nothing of the host's CCB/OMP runtime reaches the isolated harness.
    env = {name: value for name, value in os.environ.items() if not name.startswith(('CCB_', 'PI_', 'OMP_'))}
    home = tmp_path / 'home'
    home.mkdir()
    env.update(
        HOME=str(home),
        CCB_CALLER_ACTOR='worker',
        CCB_SESSION_ID='launch',
        CCB_OMP_COMPOSER_SOCKET=str(tmp_path / 'editor.sock'),
        CCB_OMP_COMPLETION_EVENTS=str(tmp_path / 'completion.jsonl'),
        CCB_OMP_DISPATCH_EVENTS=str(tmp_path / 'dispatch.jsonl'),
    )
    if nonce is not None:
        env['CCB_OMP_WORKER_NONCE'] = nonce
    return subprocess.run(['bun', str(tmp_path / 'harness.ts')], cwd=tmp_path, env=env,
                          text=True, capture_output=True, timeout=60)


@pytest.mark.parametrize('nonce', [None, ''])
def test_residency_is_unsupported_and_unregistered_without_a_worker_nonce(tmp_path, nonce):
    result = _run(tmp_path, _DEFAULT_OFF, nonce=nonce)
    assert result.returncode == 0, result.stderr


def test_residency_requires_the_exact_nonce_actor_and_launch(tmp_path):
    result = _run(tmp_path, _NONCE_GATE, nonce='n0nce-7f3a')
    assert result.returncode == 0, result.stderr


def test_fresh_worker_is_claimable_but_not_sleepable_until_its_session_is_on_disk(tmp_path):
    result = _run(tmp_path, _FRESH_WORKER, nonce='n0nce-7f3a')
    assert result.returncode == 0, result.stderr


def test_probe_blocks_without_explicit_native_evidence_on_every_gate(tmp_path):
    result = _run(tmp_path, _GATES, nonce='n0nce-7f3a')
    assert result.returncode == 0, result.stderr


def test_activity_events_move_the_epoch_and_open_native_work_blocks(tmp_path):
    result = _run(tmp_path, _EVENTS, nonce='n0nce-7f3a')
    assert result.returncode == 0, result.stderr


def test_unreceipted_delivery_blocks_sleep_and_exit_verifies_the_flushed_file(tmp_path):
    result = _run(tmp_path, _DELIVERIES, nonce='n0nce-7f3a')
    assert result.returncode == 0, result.stderr


def test_failed_delivery_blocks_until_its_native_receipt_lands(tmp_path):
    result = _run(tmp_path, _FAILED_DELIVERY, nonce='n0nce-7f3a')
    assert result.returncode == 0, result.stderr


def test_exit_needs_the_exact_snapshot_rechecks_after_flush_and_acks_once(tmp_path):
    result = _run(tmp_path, _EXIT, nonce='n0nce-7f3a')
    assert result.returncode == 0, result.stderr


def test_exit_that_cannot_start_releases_the_owner(tmp_path):
    result = _run(tmp_path, _EXIT_RELEASE, nonce='n0nce-7f3a')
    assert result.returncode == 0, result.stderr


def test_lost_exit_reply_still_exits_and_reads_answer_during_the_flush(tmp_path):
    result = _run(tmp_path, _EXIT_LOST_REPLY, nonce='n0nce-7f3a')
    assert result.returncode == 0, result.stderr


def test_cancel_aborts_only_the_named_running_task(tmp_path):
    result = _run(tmp_path, _CANCEL, nonce='n0nce-7f3a')
    assert result.returncode == 0, result.stderr


def test_task_admission_needs_every_native_gate_and_leaves_nothing_behind(tmp_path):
    result = _run(tmp_path, _ADMISSION, nonce='n0nce-7f3a')
    assert result.returncode == 0, result.stderr


def test_worker_editor_draft_is_never_cleared_and_blocks_task_but_not_reply(tmp_path):
    result = _run(tmp_path, _DRAFT, nonce='n0nce-7f3a')
    assert result.returncode == 0, result.stderr


def test_keyboard_prompt_repeating_an_anchor_binds_names_and_continues_nothing(tmp_path):
    result = _run(tmp_path, _ATTRIBUTION, nonce='n0nce-7f3a')
    assert result.returncode == 0, result.stderr
