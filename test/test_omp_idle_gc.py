"""Light idle tier: the generated OMP extension collects the Bun heap once per verified idle episode."""
from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess

import pytest

from provider_backends.omp import launcher as omp_launcher

pytestmark = pytest.mark.skipif(shutil.which('bun') is None, reason='requires OMP Bun runtime')

# The real generated extension on a fake runtime surface with event-driven time control:
# only the idle tier's long timers are virtual, socket timeouts and probes stay real.
_PRELUDE = r'''
import extension from "./extension.ts";
import assert from "node:assert/strict";
import { createConnection } from "node:net";

const realSetTimeout = globalThis.setTimeout;
const realClearTimeout = globalThis.clearTimeout;
type FakeTimer = { at: number; fire: () => void; unref: boolean };
const timers = new Map<object, FakeTimer>();
let clock = 0;
Object.assign(globalThis, {
  setTimeout: (fire: () => void, ms = 0) => {
    if (ms < 5000) return realSetTimeout(fire, ms);
    const handle: { unref(): void } = {
      unref() { const timer = timers.get(handle); if (timer) timer.unref = true; },
    };
    timers.set(handle, { at: clock + ms, fire, unref: false });
    return handle;
  },
  clearTimeout: (handle: Parameters<typeof clearTimeout>[0]) => {
    if (typeof handle === "object" && handle !== null && timers.delete(handle)) return;
    realClearTimeout(handle);
  },
});
const advance = (seconds: number) => {
  clock += seconds * 1000;
  for (const [handle, timer] of [...timers]) if (timer.at <= clock) { timers.delete(handle); timer.fire(); }
};
const pending = () => [...timers.values()];

// The hook's collections are counted and still performed by Bun's own collector.
const gcs: unknown[][] = [];
const realGc = Bun.gc;
const spy = (sync: boolean) => { gcs.push([sync]); realGc(sync); };
Object.assign(Bun, { gc: spy });

// Both run from a fresh macrotask, clear of the frames that held a dropped object.
const advanceLater = (seconds: number) => new Promise<void>(resolve =>
  realSetTimeout(() => { advance(seconds); resolve(); }, 0));
const collected = (reference: WeakRef<object>) => new Promise<boolean>(resolve =>
  realSetTimeout(() => { realGc(true); resolve(reference.deref() === undefined); }, 0));
const tick = () => new Promise<void>(resolve => realSetTimeout(resolve, 0));

let idle = true, queued = 0, draft = "", draftReads = 0, editor = true;
let hasUI: boolean | undefined = true;
let modelRelease: ((ok: boolean) => void) | null = null;
const modelRequested = Promise.withResolvers<void>();
type Entry = { id: string; parentId: string | null; type: string; data?: { payload: string } };
type Context = {
  readonly hasUI: boolean | undefined;
  isIdle?: () => boolean;
  hasPendingMessages?: () => boolean;
  readonly ui: { getEditorText?: () => string; setEditorText?: () => void };
  sessionManager: { getSessionId: () => string; getSessionFile: () => string; getLeafId: () => string;
    getEntries: () => unknown[]; getEntry: (id: string) => Entry | undefined };
  modelRegistry: { getAvailable: () => { provider: string; id: string; name: string }[] };
  model: { provider: string; id: string };
};
const makeContext = (): Context => ({
  get hasUI() { return hasUI; },
  isIdle: () => idle,
  hasPendingMessages: () => queued > 0,
  get ui() {
    return editor ? { getEditorText: () => { draftReads++; return draft; },
      setEditorText: () => { throw Error("editor mutation"); } } : {};
  },
  sessionManager: { getSessionId: () => "session", getSessionFile: () => "/synthetic/session.jsonl",
    getLeafId: () => "leaf", getEntries: () => [], getEntry: () => undefined },
  modelRegistry: { getAvailable: () => [{ provider: "p", id: "m", name: "M" }] },
  model: { provider: "p", id: "m" },
});
const ctx = makeContext();
type Handler = (event: unknown, context: unknown) => unknown;
const handlers = new Map<string, Handler[]>();
const pi = {
  on(name: string, handler: Handler) {
    const list = handlers.get(name) ?? [];
    list.push(handler);
    handlers.set(name, list);
  },
  sendMessage: () => { throw Error("unexpected send"); },
  setModel: () => {
    const { promise, resolve } = Promise.withResolvers<boolean>();
    modelRelease = resolve;
    modelRequested.resolve();
    return promise;
  },
};
extension(pi);
const emit = async (name: string, event: unknown = {}, context: unknown = ctx) => {
  for (const handler of handlers.get(name) ?? []) await handler(event, context);
};
'''

_EPISODES = r'''
const socketPath = process.env.CCB_OMP_COMPOSER_SOCKET!;
// One request over the real bridge socket, retried only until it is listening.
// Reply shapes are the hook's own contract under test.
type ModelReply = { model: { provider: string; id: string }; runtime_instance_id: string;
  session_id: string; thinking_level: string; model_revision: string };
type BindingReply = { session_id: string; leaf_id: string; state: string };
type HistoryReply = { anchor_leaf_id: string; entries: Entry[];
  entry_chunks: { entry_id: string; offset: number; total_bytes: number; data: string }[];
  next_cursor: string | null };
const attempt = <Reply>(request: object): Promise<Reply> => {
  const { promise, resolve, reject } = Promise.withResolvers<Reply>();
  const client = createConnection(socketPath);
  client.on("error", reject);
  client.setTimeout(1000, () => { client.destroy(); reject(Error("bridge timeout")); });
  client.on("connect", () => client.write(JSON.stringify({ actor: "", launch_session_id: "", ...request }) + "\n"));
  const chunks: Buffer[] = [];               // a page reply spans many socket chunks
  client.on("data", (data: Buffer) => {
    chunks.push(data);
    if (!data.includes(10)) return;
    client.destroy();
    resolve(JSON.parse(Buffer.concat(chunks).toString()) as Reply);
  });
  return promise;
};
const ask = async <Reply>(request: object) => {
  for (let left = 0; ; left++) {
    try { return await attempt<Reply>(request); }
    catch (error) {
      const code = error instanceof Error && "code" in error ? error.code : undefined;
      if (left === 400 || (code !== "ECONNREFUSED" && code !== "ENOENT")) throw error;
      await tick();
    }
  }
};

// Startup opens an idle episode: one unref'd timer at the default delay, one
// collection when due, nothing more for the rest of the episode.
await emit("session_start");
assert.equal(pending().length, 1);
assert.equal(pending()[0].unref, true);
assert.equal(pending()[0].at, 300_000);
advance(299);
assert.equal(gcs.length, 0);
advance(1);
assert.deepEqual(gcs, [[true]]);
advance(86400 * 7);
assert.equal(gcs.length, 1);
assert.equal(pending().length, 0);

// Activity closes the episode; every later agent_end or session (re)bind opens
// one new episode however often the runtime repeats the event.
for (const event of ["agent_end", "session_switch", "session_branch", "session_tree"]) {
  await emit("agent_start");
  const before = gcs.length;
  for (let repeat = 0; repeat < 3; repeat++) await emit(event);
  assert.equal(pending().length, 1, event);
  assert.equal(pending()[0].at, clock + 300_000, event);
  advance(299);
  assert.equal(gcs.length, before, event);
  advance(1);
  assert.equal(gcs.length, before + 1, event);
  await emit("agent_start");
  assert.equal(pending().length, 0, event);
  advance(86400);
  assert.equal(gcs.length, before + 1, event);
}

// Every gate is read on the live binding when the timer is due and needs
// affirmative native evidence; a failed gate spends the episode without polling,
// and the next episode collects again once the state is known and idle.
const blocked = async (name: string, arrange: () => void, restore: () => void, busy = false) => {
  arrange();
  await emit("agent_end");
  const before = gcs.length, reads = draftReads;
  advance(300);
  assert.equal(gcs.length, before, name + " collected");
  assert.equal(pending().length, 0, name + " retried");
  if (busy) assert.equal(draftReads, reads, name + " read the draft");
  restore();
  await emit("agent_end"); advance(300);
  assert.equal(gcs.length, before + 1, name + " stayed closed");
};
await blocked("streaming", () => { idle = false; }, () => { idle = true; }, true);
await blocked("pending messages", () => { queued = 1; }, () => { queued = 0; });
await blocked("composer draft", () => { draft = "unsent work"; }, () => { draft = ""; });
await blocked("unreadable composer", () => { editor = false; }, () => { editor = true; });
await blocked("unknown editor", () => { hasUI = undefined; }, () => { hasUI = true; });
const isIdle = ctx.isIdle, hasPending = ctx.hasPendingMessages;
await blocked("unknown idle state", () => { ctx.isIdle = undefined; }, () => { ctx.isIdle = isIdle; }, true);
await blocked("unknown queue state", () => { ctx.hasPendingMessages = undefined; }, () => { ctx.hasPendingMessages = hasPending; });
// Without a UI there is no draft to protect.
hasUI = false; editor = false;
const beforeHeadless = gcs.length;
await emit("agent_end"); advance(300);
assert.equal(gcs.length, beforeHeadless + 1);
hasUI = true; editor = true;

// Without Bun's own collector there is nothing to arm.
Object.assign(Bun, { gc: undefined });
await emit("agent_end");
assert.equal(pending().length, 0);
Object.assign(Bun, { gc: spy });

// Model control in flight is activity: a held set_model spends the episode, its
// completion lets the next one collect, and the session binding never moves.
const models = await ask<ModelReply>({ operation: "models" });
const before = await ask<BindingReply>({ operation: "inspect" });
const switching = ask<ModelReply>({ operation: "set_model", idempotency_key: "k1", model: models.model,
  runtime_instance_id: models.runtime_instance_id, session_id: models.session_id,
  expected_model: models.model, expected_thinking: models.thinking_level,
  expected_model_revision: models.model_revision });
await modelRequested.promise;
const beforeModel = gcs.length;
await emit("agent_end");
advance(300);
assert.equal(gcs.length, beforeModel);
assert.equal(pending().length, 0);
assert.ok(modelRelease);
modelRelease(true);
assert.deepEqual((await switching).model, models.model);
await emit("agent_end"); advance(300);
assert.equal(gcs.length, beforeModel + 1);
for (let look = 0; look < 2; look++) {
  const after = await ask<BindingReply>({ operation: "inspect" });
  assert.equal(after.session_id, before.session_id);
  assert.equal(after.leaf_id, before.leaf_id);
  assert.equal(after.state, "empty");
}

// Opening an episode lets the chunked-record cache go before the sustained idle:
// a record only it still held becomes collectable, and a cursor signed before
// that keeps paging the identical record.
const build = (id: string): Entry => id === "big"
  ? { id, parentId: "small", type: "custom", data: { payload: "p".repeat(700_000) } }
  : { id: "small", parentId: null, type: "message" };
const store = new Map<string, Entry>();
ctx.sessionManager.getEntry = (id: string) => {
  const hit = store.get(id);
  if (hit) return hit;
  const made = build(id);
  store.set(id, made);
  return made;
};
ctx.sessionManager.getLeafId = () => "big";
const page = (fields: object) => ask<HistoryReply>({ operation: "history_page", limit: 4,
  runtime_instance_id: models.runtime_instance_id, session_id: models.session_id, ...fields });
await emit("session_start");
const first = await page({});
assert.equal(first.anchor_leaf_id, "big");
assert.equal(first.entry_chunks.length, 1);
assert.ok(first.next_cursor);
// Only the cache can still hold the serialized record.
const cachedRecord = () => { const record = store.get("big"); assert.ok(record); store.delete("big"); return new WeakRef(record); };
const reference = cachedRecord();
assert.equal(await collected(reference), false);
const beforeCache = gcs.length;
await emit("agent_end");
assert.equal(await collected(reference), true);
await advanceLater(300);
assert.equal(gcs.length, beforeCache + 1);
const expected = Buffer.from(JSON.stringify(build("big")));
assert.equal(first.entry_chunks[0].total_bytes, expected.length);
const parts = [Buffer.from(first.entry_chunks[0].data, "base64")];
let offset = parts[0].length;
let cursor = first.next_cursor;
const seen: string[] = [];
for (let pages = 0; cursor && pages < 12; pages++) {
  const next = await page({ cursor });
  for (const chunk of next.entry_chunks) {
    assert.equal(chunk.entry_id, "big");
    assert.equal(chunk.offset, offset);
    const part = Buffer.from(chunk.data, "base64");
    assert.ok(part.equals(expected.subarray(offset, offset + part.length)));
    offset += part.length;
    parts.push(part);
  }
  seen.push(...next.entries.map((entry) => entry.id));
  cursor = next.next_cursor;
}
assert.ok(parts[0].equals(expected.subarray(0, parts[0].length)));
assert.equal(offset, expected.length);
assert.deepEqual(seen, ["small"]);

// A pending timer never pins the context that armed it.
const armRetiredContext = async () => {
  const retired = makeContext();
  await emit("agent_end", {}, retired);
  const reference = new WeakRef(retired);
  await emit("session_switch");
  return reference;
};
const retiredReference = await armRetiredContext();
assert.equal(pending().length, 1);
assert.equal(await collected(retiredReference), true);
assert.equal(pending().length, 1);

// Teardown closes the episode, and a callback already held cannot collect after it.
const armed = pending()[0];
await emit("session_shutdown");
assert.equal(pending().length, 0);
armed.fire();
assert.equal(gcs.length, beforeCache + 1);
assert.equal(pending().length, 0);
'''

_SETTING = r'''
// argv[2] is the expected delay in seconds; 0 means the tier opted out.
const seconds = Number(process.argv[2]);
await emit("session_start");
if (seconds === 0) {
  assert.equal(pending().length, 0);
  advance(86400 * 2);
  assert.equal(gcs.length, 0);
} else {
  assert.equal(pending().length, 1);
  assert.equal(pending()[0].at, seconds * 1000);
  advance(seconds - 1);
  assert.equal(gcs.length, 0);
  advance(1);
  assert.deepEqual(gcs, [[true]]);
}
'''

# The native allocator may keep freed pages. Check reachability here, not RSS.
_HEAP = r'''
const rows = (count: number) => {
  const out: { id: number; buf: number[]; text: string }[] = [];
  for (let index = 0; index < count; index++)
    out.push({ id: index, buf: new Array(1000).fill(index + 0.5), text: "row " + index + "x".repeat(200) });
  return out;
};
const live = rows(128);
// Only a weak reference escapes, so the garbage never sits in this frame.
const dropGarbage = () => { const garbage = rows(512); return new WeakRef(garbage); };
await emit("session_start");               // opens the idle episode, 60 s configured
const reference = dropGarbage();
await advanceLater(30);                    // half the delay: not collected yet
assert.deepEqual(gcs, []);
await advanceLater(30);                    // sustained idle: exactly one collection
assert.deepEqual(gcs, [[true]]);
assert.equal(reference.deref(), undefined);
assert.equal(live[127].buf[0], 127.5);
'''


def _run(tmp_path: Path, body: str, *, idle_gc: str | None = None, socket: bool = True,
         args: tuple[str, ...] = ()) -> subprocess.CompletedProcess[str]:
    (tmp_path / 'extension.ts').write_text(omp_launcher._omp_completion_extension_source(), encoding='utf-8')
    (tmp_path / 'harness.ts').write_text(_PRELUDE + body, encoding='utf-8')
    # Nothing of the host's CCB/OMP runtime reaches the isolated harness.
    env = {name: value for name, value in os.environ.items() if not name.startswith(('CCB_', 'PI_', 'OMP_'))}
    home = tmp_path / 'home'
    home.mkdir()
    env.update(
        HOME=str(home),
        CCB_OMP_COMPOSER_SOCKET=str(tmp_path / 'editor.sock') if socket else '',
        CCB_OMP_COMPLETION_EVENTS=str(tmp_path / 'completion.jsonl'),
        CCB_OMP_DISPATCH_EVENTS=str(tmp_path / 'dispatch.jsonl'),
    )
    if idle_gc is not None:
        env['CCB_OMP_IDLE_GC_SECONDS'] = idle_gc
    return subprocess.run(['bun', str(tmp_path / 'harness.ts'), *args], cwd=tmp_path, env=env,
                          text=True, capture_output=True, timeout=60)


def test_idle_gc_collects_once_per_verified_idle_episode(tmp_path):
    result = _run(tmp_path, _EPISODES)
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize('setting, seconds', [
    (None, 300), ('', 300), ('abc', 300), ('0', 0), (' 0 ', 0), ('-3', 0),
    ('0.5', 10), ('5', 10), ('90', 90), ('1e9', 86400), ('Infinity', 86400),
])
def test_idle_gc_setting_opts_out_defaults_and_clamps(tmp_path, setting, seconds):
    result = _run(tmp_path, _SETTING, idle_gc=setting, socket=False, args=(str(seconds),))
    assert result.returncode == 0, result.stderr


def test_idle_gc_collects_dead_turn_and_preserves_live_state(tmp_path):
    result = _run(tmp_path, _HEAP, idle_gc='60', socket=False)
    assert result.returncode == 0, result.stderr
