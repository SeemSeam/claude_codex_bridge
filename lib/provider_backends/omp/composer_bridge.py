"""OMP-only native editor and reply bridge in the managed completion extension.

Reply ingress v1 uses actor/launch-bound ``reply_capabilities`` to discover the
runtime/session binding. ``reply_deliver`` accepts delivery_id and body;
``reply_status`` accepts delivery_id plus optional body/body_sha256. Both require
that exact runtime/session. States are pending, received, missing, or unknown;
only native ccb-reply custom_message entries also verified in the session JSONL
authorize a received receipt with delivery_id/body_sha256. Owner-private fsynced
intents hold ambiguous attempts across restarts, never replaying them.
Admission and native processing have separate lifetimes, so busy owners can
admit multiple aside messages without interruption.

Task ingress v1 reuses the durable receipt engine with separate ccb-task keys.
Admission requires an idle owner, no pending messages, and an empty composer;
request binding is established from the CCB dispatch journal before the native
nextTurn message. Business completion remains the completion event contract.

Native history v1 walks only the active parent chain with getEntry/getLeafId.
Signed ancestry_page/history_page cursors bind an immutable anchor to the owner,
runtime, session and branch generation; appends preserve them, tree/session
changes invalidate them. Pages carry bounded raw records or base64 JSON byte
chunks for oversized records, including non-message metadata without omission.

Residency v1 is the cooperative native sleep protocol. A worker uses
``residency_probe``/``residency_exit``/``residency_cancel`` with its nonce.
An ordinary launch uses ``interactive_probe``/``interactive_exit`` on its
private editor socket with the actor and launch identity. A probe reports
the inspect binding plus session_path, activity_epoch and ingress_ready, the
fresh-worker claim gate that neither implies nor is implied by ``idle``; idle
needs affirmative native evidence on every gate. A keyboard prompt counts as
native work from its input until its turn starts, so nothing is admitted or
exited over a turn that is still starting. An exit must repeat the exact
probed snapshot, is serialized with delivery admission, flushes the session and
reobserves the owner after every yield before refusing further CCB mutations
and leaving through the documented ctx.shutdown() once its reply is written. A
cancel aborts only the running turn of the task a verified dispatch admitted;
a prompt typed at the keyboard names no task, binds no request and continues
none, whatever its first line says. A worker's editor belongs to the person at
the keyboard: CCB never clears it, and a task is admitted only into an empty
one. ``clear`` keeps its ordinary meaning on every other launch.
"""

IMPORTS = '''import { createServer, createConnection } from "node:net";
import { chmodSync, lstatSync, unlinkSync } from "node:fs";
import { createHash as replyCreateHash, createHmac as historyHmac, randomBytes as historyRandomBytes } from "node:crypto";
import { open as replyOpen } from "node:fs/promises";
import { openSync as replyOpenSync, closeSync as replyCloseSync, fstatSync as replyFstatSync,
  readFileSync as replyReadSync, writeSync as replyWriteSync, fsyncSync as replyFsyncSync,
  constants as replyFsConstants } from "node:fs";
import { dirname as replyDirname, resolve as residencyResolve } from "node:path";
'''

BRIDGE = r'''
  let editorContext: any = null;
  let editorServer: ReturnType<typeof createServer> | null = null;
  const editorPath = process.env.CCB_OMP_COMPOSER_SOCKET || "";
  let modelControlBusy = false;
  const modelAttempts = new Map<string, { signature: string, result: Promise<any> }>();
  let historyGeneration = 0;
  // Status is observed inside the native process, never inferred from a guest clock.
  let statusSession = "";
  let statusStartedAt: string | null = null;
  let statusStartedTick: number | null = null;
  let statusStep: string | null = null;
  let todoResolved: { leaf: string | null, value: any } | null = null;
  let todoPending: { leaf: string | null, cursor: string | null, seen: Set<string> } | null = null;
  const resetNativeStatus = () => {
    statusSession = ""; statusStartedAt = null; statusStartedTick = null; statusStep = null;
    todoResolved = null; todoPending = null;
  };
  const normalizeStatusIntent = (value: unknown) => typeof value === "string"
    ? value.trim().replace(/\s*\.+$/, "").trim().slice(0, 512) || null : null;
  const summarizeTodos = (phases: any) => {
    if (!Array.isArray(phases) || !phases.every((phase: any) => phase && typeof phase.name === "string" &&
        Array.isArray(phase.tasks) && phase.tasks.every((task: any) => task && typeof task.content === "string" &&
          ["pending", "in_progress", "completed", "abandoned", "blocked"].includes(task.status)))) return null;
    const value: any = { available: true, done: 0, total: 0, in_progress: 0, blocked: 0, items: [], truncated: false };
    for (const phase of phases) for (const task of phase.tasks) {
      value.total++;
      if (["completed", "abandoned"].includes(task.status)) value.done++;
      if (task.status === "in_progress") value.in_progress++;
      if (task.status === "blocked") value.blocked++;
      if (value.items.length < 16 || task.status === "in_progress") {
        const item = { content: task.content.slice(0, 256), status: task.status,
          phase: phase.name.slice(0, 128), ...(typeof task.blocker === "string" ? { blocker: task.blocker.slice(0, 256) } : {}) };
        if (task.status === "in_progress") value.items.unshift(item); else value.items.push(item);
        if (value.items.length > 16) { value.items.pop(); value.truncated = true; }
      } else value.truncated = true;
      if (task.content.length > 256 || phase.name.length > 128 || task.blocker?.length > 256) value.truncated = true;
    }
    while (Buffer.byteLength(JSON.stringify(value)) > 6144 && value.items.length) { value.items.pop(); value.truncated = true; }
    return value;
  };
  const nativeTodos = (ctx: any) => {
    const manager = ctx.sessionManager;
    if (typeof manager?.getEntry !== "function" || typeof manager?.getLeafId !== "function") return { available: false };
    const leaf = manager.getLeafId() ?? null;
    if (todoResolved?.leaf === leaf) return todoResolved.value;
    if (!todoPending) todoPending = { leaf, cursor: leaf, seen: new Set() };
    const pending = todoPending;
    for (let work = 0; work < 256; work++) {
      let value: any = null;
      if (todoResolved && pending.cursor === todoResolved.leaf) value = todoResolved.value;
      else if (pending.cursor === null) value = summarizeTodos([]);
      else {
        if (pending.seen.has(pending.cursor)) { todoPending = null; return { available: false }; }
        pending.seen.add(pending.cursor);
        const entry = manager.getEntry(pending.cursor);
        if (!entry) { todoPending = null; return { available: false }; }
        if (entry.type === "custom" && entry.customType === "user_todo_edit") value = summarizeTodos(entry.data?.phases);
        const message = entry.type === "message" ? entry.message : null;
        if (message?.role === "toolResult" && message.toolName === "todo" && !message.isError && message.details?.op !== "view")
          value = summarizeTodos(message.details?.phases);
        pending.cursor = entry.parentId ?? null;
      }
      if (value) {
        todoResolved = { leaf: pending.leaf, value }; todoPending = null;
        return pending.leaf === leaf ? value : { available: false };
      }
    }
    return { available: false };
  };
  const nativeStatus = (ctx: any, sessionId: string) => {
    if (statusSession !== sessionId) { resetNativeStatus(); statusSession = sessionId; }
    const streaming = !ctx.isIdle();
    return { available: true, source: "native_events", session_id: sessionId, observed_at: new Date().toISOString(),
      is_streaming: streaming, started_at: streaming ? statusStartedAt : null,
      elapsed_ms: streaming && statusStartedTick !== null ? Math.max(0, Math.floor(performance.now() - statusStartedTick)) : null,
      step: streaming ? statusStep : null, todos: nativeTodos(ctx) };
  };
  pi.on("agent_start", async (_event: any, ctx: any) => {
    editorContext = ctx; statusSession = String(ctx.sessionManager?.getSessionId?.() || "");
    statusStartedAt = new Date().toISOString(); statusStartedTick = performance.now(); statusStep = null;
    idleGcCancel();
  });
  pi.on("agent_end", async (_event: any, ctx: any) => {
    editorContext = ctx; statusStartedAt = null; statusStartedTick = null; statusStep = null;
    idleGcArm();
  });
  pi.on("tool_execution_start", async (event: any, ctx: any) => {
    editorContext = ctx;
    const intent = normalizeStatusIntent(event.intent);
    if (intent) statusStep = intent;
  });
  pi.on("message_update", async (event: any, ctx: any) => {
    editorContext = ctx;
    const content = event.message?.content;
    if (!Array.isArray(content)) return;
    for (let index = content.length - 1; index >= 0; index--) {
      const block = content[index];
      const intent = block?.type === "toolCall" ? normalizeStatusIntent(block.arguments?.i) : null;
      if (intent) { statusStep = intent; break; }
    }
  });
  // One chunked record, never a session replica. Records above this retained
  // byte budget remain readable but are serialized transiently for each page.
  let historySerialized: { session: string, generation: number, entry: any, bytes: Buffer } | null = null;
  const historySerializedBudget = 32 * 1024 * 1024;
  const historySecret = historyRandomBytes(32);
  const historySign = (text: string) => historyHmac("sha256", historySecret).update(text).digest("base64url");
  const historyCursor = (value: any) => {
    const text = Buffer.from(JSON.stringify(value)).toString("base64url");
    return text + "." + historySign(text);
  };
  const historyPage = (request: any, ctx: any, base: any) => {
    const fail = (error: string, status_code = 409) => ({ ...base, error, status_code });
    const manager = ctx.sessionManager;
    if (!base.session_id || request.runtime_instance_id !== runtimeInstanceId || request.session_id !== base.session_id)
      return fail("OMP history binding changed; refresh");
    if (typeof manager?.getEntry !== "function" || typeof manager?.getLeafId !== "function")
      return fail("OMP native history unavailable", 503);
    const limit = request.limit ?? 128;
    const budget = request.max_bytes ?? 262144;
    if (!Number.isInteger(limit) || limit < 1 || limit > 128 ||
        !Number.isInteger(budget) || budget < 4096 || budget > 262144)
      return fail("Invalid OMP history page budget", 400);
    const kind = request.operation;
    let position: any = { s: base.session_id, g: historyGeneration, k: kind,
      a: base.leaf_id, n: base.leaf_id, o: 0 };
    if (request.cursor != null) {
      if (typeof request.cursor !== "string" || request.cursor.length > 4096)
        return fail("Invalid OMP history cursor");
      const parts = request.cursor.split(".");
      if (parts.length !== 2 || historySign(parts[0]) !== parts[1])
        return fail("Invalid OMP history cursor");
      try { position = JSON.parse(Buffer.from(parts[0], "base64url").toString("utf8")); }
      catch { return fail("Invalid OMP history cursor"); }
      if (position.s !== base.session_id || position.g !== historyGeneration || position.k !== kind)
        return fail("OMP history branch changed; refresh");
    }
    const result: any = { ...base, anchor_leaf_id: position.a,
      branch_id: runtimeInstanceId + ":" + historyGeneration, branch_generation: historyGeneration,
      ...(kind === "ancestry_page" ? { parent_links: [] } : { entries: [], entry_chunks: [] }),
      start_cursor: historyCursor(position), next_cursor: null, has_more: false };
    // Account for the UTF-8 envelope, both opaque cursors and base64 expansion,
    // including the terminating newline. Only serialize each raw entry once.
    let payloadBytes = 0;
    let count = 0;
    const envelopeBytes = (next: any) => Buffer.byteLength(JSON.stringify({ ...result,
      ...(kind === "ancestry_page" ? { parent_links: [] } : { entries: [], entry_chunks: [] }),
      has_more: next.n != null, next_cursor: next.n != null ? historyCursor(next) : null }), "utf8") + 1;
    while (position.n != null && count < limit) {
      const entry = manager.getEntry(position.n);
      if (!entry || entry.id !== position.n) return fail("OMP history chain unavailable; refresh");
      const next = { ...position, n: entry.parentId ?? null, o: 0 };
      if (kind === "ancestry_page") {
        const link = [entry.id, entry.parentId ?? null];
        const size = Buffer.byteLength(JSON.stringify(link), "utf8") + (count ? 1 : 0);
        if (envelopeBytes(next) + payloadBytes + size > budget) break;
        result.parent_links.push(link);
        payloadBytes += size;
      } else {
        const cached = historySerialized;
        const bytes = cached?.session === base.session_id && cached.generation === historyGeneration && cached.entry === entry
          ? cached.bytes : Buffer.from(JSON.stringify(entry), "utf8");
        const size = bytes.length + (count ? 1 : 0);
        if (position.o > 0 || envelopeBytes(next) + size > budget) {
          if (count > 0) break;
          if (bytes.length <= historySerializedBudget)
            historySerialized = { session: base.session_id, generation: historyGeneration, entry, bytes };
          else historySerialized = null;
          const chunk = { entry_id: entry.id, encoding: "base64", offset: position.o,
            total_bytes: bytes.length, data: "" };
          const partial = { ...position, o: bytes.length };
          const overhead = Math.max(envelopeBytes(partial), envelopeBytes(next)) +
            Buffer.byteLength(JSON.stringify(chunk), "utf8");
          const length = Math.min(bytes.length - position.o, Math.floor((budget - overhead) / 4) * 3);
          if (length <= 0) return fail("OMP history page envelope exceeds budget", 400);
          chunk.data = bytes.subarray(position.o, position.o + length).toString("base64");
          result.entry_chunks.push(chunk);
          position.o += length;
          if (position.o === bytes.length) { position = next; historySerialized = null; }
          break;
        }
        if (envelopeBytes(next) + payloadBytes + size > budget) break;
        result.entries.push(entry);
        payloadBytes += size;
      }
      position = next;
      count++;
    }
    result.has_more = position.n != null;
    result.next_cursor = result.has_more ? historyCursor(position) : null;
    return result;
  };
  // Admission is serialized, not native processing: sendMessage may resolve
  // only after an entire business turn. Never put that promise on this tail.
  let replyAdmission = Promise.resolve();
  const replyAttempts = new Map<string, { hash: string, failed: boolean, processing: Promise<void> | null }>();
  const replyHash = (body: string) => replyCreateHash("sha256").update(body, "utf8").digest("hex");
  const replyIntentPath = (typeof eventPath === "string" && eventPath ? eventPath : editorPath) + ".reply-intents.jsonl";
  const replyJournal = (record?: any) => {
    const fd = replyOpenSync(replyIntentPath, replyFsConstants.O_RDWR | replyFsConstants.O_APPEND |
      replyFsConstants.O_CREAT | replyFsConstants.O_NOFOLLOW, 0o600);
    try {
      const stat = replyFstatSync(fd);
      if (!stat.isFile() || stat.uid !== process.getuid?.() || (stat.mode & 0o077) || stat.size > 1024 * 1024)
        throw Error("unsafe or full reply intent journal");
      const text = replyReadSync(fd, "utf8");
      if (text && !text.endsWith("\n")) throw Error("partial reply intent journal");
      const records = text.split("\n").filter(Boolean).map((line: string) => {
        const value = JSON.parse(line);
        if (typeof value.actor !== "string" || typeof value.launch_session_id !== "string" ||
            typeof value.session_id !== "string" || typeof value.delivery_id !== "string" ||
            !/^[a-f0-9]{64}$/.test(value.body_sha256)) throw Error("invalid reply intent");
        return value;
      });
      if (record) {
        const bytes = Buffer.from(JSON.stringify(record) + "\n");
        if (stat.size + bytes.length > 1024 * 1024) throw Error("full reply intent journal");
        let offset = 0;
        while (offset < bytes.length) {
          const written = replyWriteSync(fd, bytes, offset, bytes.length - offset);
          if (!written) throw Error("short reply intent write");
          offset += written;
        }
        replyFsyncSync(fd);
        const directory = replyOpenSync(replyDirname(replyIntentPath), replyFsConstants.O_RDONLY | replyFsConstants.O_DIRECTORY);
        try { replyFsyncSync(directory); } finally { replyCloseSync(directory); }
      }
      return records;
    } finally { replyCloseSync(fd); }
  };
  // Read only the bounded JSONL tail, never trust an in-memory append as a
  // receipt. Older records outside this budget remain held, not replayed.
  const replyOnDisk = async (path: string, matches: any[], customType = "ccb-reply") => {
    let file: any;
    try {
      file = await replyOpen(path, "r");
      const size = (await file.stat()).size;
      const length = Math.min(size, 4 * 1024 * 1024);
      const start = size - length;
      const buffer = Buffer.allocUnsafe(length);
      const { bytesRead } = await file.read(buffer, 0, length, start);
      const text = buffer.subarray(0, bytesRead).toString("utf8");
      const lines = text.split("\n");
      if (start > 0) lines.shift(); // May start in a record or UTF-8 code point.
      lines.pop(); // Only newline-terminated records are persisted receipts.
      const found = lines.some((line: string) => {
        let entry: any;
        try { entry = JSON.parse(line); } catch { return false; }
        return entry.type === "custom_message" && entry.customType === customType &&
          matches.some((match: any) => entry.id === match.id &&
            entry.details?.delivery_id === match.details.delivery_id &&
            entry.details?.body_sha256 === match.details.body_sha256 &&
            typeof entry.content === "string" && replyHash(entry.content) === match.details.body_sha256);
      });
      if (found) await file.sync();
      return found;
    } catch (error: any) {
      if (error.code === "ENOENT") return false;
      throw error;
    } finally { await file?.close(); }
  };
  const replyOperation = async (request: any, task = false) => {
    const customType = task ? "ccb-task" : "ccb-reply";
    const ingress = task ? "task" : "reply";
    const ctx = editorContext;
    const sessionId = String(ctx?.sessionManager?.getSessionId?.() || "");
    const base = { runtime_instance_id: runtimeInstanceId, session_id: sessionId };
    const unknown = (reason: string, status_code = 409) => ({ ...base, state: "unknown", reason, status_code });
    if (request.actor !== actor || request.launch_session_id !== launchSessionId || !ctx || !sessionId)
      return unknown("reply_binding_unavailable");
    if (request.operation === "reply_capabilities") {
      if (typeof pi.sendMessage !== "function" || typeof ctx.sessionManager?.getEntries !== "function")
        return unknown("reply_ingress_unavailable", 503);
      if (task && (typeof ctx.hasPendingMessages !== "function" || !ctx.hasUI ||
          typeof ctx.ui?.getEditorText !== "function" || typeof ctx.isIdle !== "function" ||
          typeof bindDispatchedInput !== "function")) return unknown("task_ingress_unavailable", 503);
      return { ...base, [ingress + "_ingress_version"]: 1 };
    }
    if (request.runtime_instance_id !== runtimeInstanceId || request.session_id !== sessionId)
      return unknown("reply_binding_changed");
    if (residencyExiting && request.operation !== "reply_status")
      return { ...base, state: "blocked", reason: "owner_exiting" };
    const id = request.delivery_id;
    if (typeof id !== "string" || !id || id.length > 256)
      return unknown("invalid_delivery_id", 400);
    const delivering = request.operation === "reply_deliver";
    if ((delivering || request.body !== undefined) &&
        (typeof request.body !== "string" || Buffer.byteLength(request.body, "utf8") > 256 * 1024))
      return unknown("invalid_reply_body", 400);
    const hash = typeof request.body === "string" ? replyHash(request.body) : request.body_sha256;
    if (hash !== undefined && (typeof hash !== "string" || !/^[a-f0-9]{64}$/.test(hash)))
      return unknown("invalid_reply_hash", 400);
    if (request.body_sha256 !== undefined && request.body_sha256 !== hash)
      return unknown("reply_body_conflict");
    // Session identity is part of the key. Never use another session's receipt
    // or replay a held attempt, including after sendMessage rejects.
    const key = JSON.stringify([ingress, sessionId, id]);
    const previous = replyAttempts.get(key);
    let intents: any[];
    try { intents = replyJournal().filter((record: any) => record.actor === actor &&
      record.launch_session_id === launchSessionId && record.session_id === sessionId && record.delivery_id === id &&
      (record.ingress || "reply") === ingress); }
    catch { return unknown("reply_intent_unknown", 503); }
    if (intents.some((record: any) => hash !== undefined && record.body_sha256 !== hash))
      return unknown("reply_body_conflict");
    let entries: any;
    try { entries = ctx.sessionManager?.getEntries?.(); }
    catch { return unknown("reply_entries_unavailable", 503); }
    if (!Array.isArray(entries)) return unknown("reply_entries_unavailable", 503);
    const matches = entries.filter((entry: any) => entry.type === "custom_message" &&
      entry.customType === customType && entry.details?.delivery_id === id);
    if ((previous && hash !== undefined && previous.hash !== hash) ||
        matches.some((entry: any) => (hash !== undefined && entry.details?.body_sha256 !== hash) ||
          typeof entry.content !== "string" || replyHash(entry.content) !== entry.details?.body_sha256))
      return unknown("reply_body_conflict");
    if (matches.length) {
      const persistedHash = matches[0].details.body_sha256;
      if (matches.some((entry: any) => entry.details.body_sha256 !== persistedHash) ||
          intents.some((record: any) => record.body_sha256 !== persistedHash) ||
          (previous && previous.hash !== persistedHash)) return unknown("reply_body_conflict");
      const sessionFile = ctx.sessionManager?.getSessionFile?.();
      if (typeof sessionFile !== "string" || !sessionFile) return unknown("reply_persistence_unavailable", 503);
      let persisted = false;
      try {
        if (typeof ctx.sessionManager.flush === "function") await ctx.sessionManager.flush();
        persisted = await replyOnDisk(sessionFile, matches, customType);
      } catch { return unknown("reply_persistence_unknown", 502); }
      if (editorContext !== ctx || String(ctx.sessionManager?.getSessionId?.() || "") !== sessionId ||
          ctx.sessionManager?.getSessionFile?.() !== sessionFile)
        return { runtime_instance_id: runtimeInstanceId,
          session_id: String(editorContext?.sessionManager?.getSessionId?.() || ""),
          state: "unknown", reason: "reply_binding_changed", status_code: 409 };
      if (!persisted) return { ...base, state: "pending", delivery_id: id, body_sha256: persistedHash };
      return { ...base, state: "received", delivery_id: id, body_sha256: persistedHash };
    }
    if (previous) return { ...base, state: previous.failed ? "unknown" : "pending",
      delivery_id: id, body_sha256: previous.hash,
      ...(previous.failed ? { reason: "reply_processing_unknown" } : {}) };
    if (intents.length) return { ...base, state: "unknown", reason: "reply_processing_unknown",
      delivery_id: id, body_sha256: intents[0].body_sha256 };
    if (!delivering) return { ...base, state: "missing", delivery_id: id };
    // Never evict unresolved/failed admissions: eviction would permit replay.
    // Receipted attempts may be evicted because native entries deduplicate them.
    if (replyAttempts.size >= 256) {
      for (const [oldKey, attempt] of replyAttempts) {
        const [oldIngress, oldSession, oldId] = JSON.parse(oldKey);
        if (oldIngress === ingress && oldSession === sessionId && !attempt.processing && entries.some((entry: any) =>
            entry.type === "custom_message" && entry.customType === customType &&
            entry.details?.delivery_id === oldId && entry.details?.body_sha256 === attempt.hash)) {
          replyAttempts.delete(oldKey);
          break;
        }
      }
    }
    if (replyAttempts.size >= 256) return unknown("reply_admission_full", 503);
    if (typeof pi.sendMessage !== "function") return unknown("reply_ingress_unavailable", 503);
    // Final admission is inside the native owner. A rejected admission has no
    // journal intent and may be retried; an ambiguous send is never replayed.
    if (task && (typeof ctx.hasPendingMessages !== "function" || typeof bindDispatchedInput !== "function"))
      return unknown("task_ingress_unavailable", 503);
    // A task enters an idle owner with nothing queued and an empty editor. A worker must also
    // pass every native gate sleep demands, an input still starting its turn included.
    if (task && ((workerNonce && !residencyObserve().ingress_ready) ||
        !ctx.isIdle() || ctx.hasPendingMessages() || modelControlBusy || ctx.ui.getEditorText() !== ""))
      return { ...base, state: "blocked", reason: "owner_busy_or_draft" };
    try { replyJournal({ ingress, actor, launch_session_id: launchSessionId, session_id: sessionId,
      delivery_id: id, body_sha256: hash }); }
    catch {
      replyAttempts.set(key, { hash: hash as string, failed: true, processing: null });
      return unknown("reply_intent_unknown", 503);
    }
    const attempt = { hash: hash as string, failed: false, processing: null as Promise<void> | null };
    replyAttempts.set(key, attempt);
    try {
      if (task && !bindDispatchedInput(request.body, "ccb_native_task")) {
        attempt.failed = true;
        return unknown("task_dispatch_binding_missing");
      }
      if (task) residencyTrackTask(request.body);
      const processing = pi.sendMessage({ customType, content: request.body,
        display: true, details: { delivery_id: id, body_sha256: hash } },
        { deliverAs: task ? "nextTurn" : "aside", triggerTurn: true });
      attempt.processing = Promise.resolve(processing).then(() => {}, () => { attempt.failed = true; })
        .finally(() => { attempt.processing = null; });
    } catch { attempt.failed = true; }
    return { ...base, state: attempt.failed ? "unknown" : "pending", delivery_id: id, body_sha256: hash,
      ...(attempt.failed ? { reason: "reply_processing_unknown" } : {}) };
  };
  // Idle requires affirmative native evidence at every gate. Worker requests
  // also repeat the nonce given to the process by its wrapper.
  const workerNonce = process.env.CCB_OMP_WORKER_NONCE || "";
  const residencyExitAction = Symbol("residency.exit");
  let activityEpoch = 0;
  let residencyExiting = false;
  let residencyAgentActive = false;
  let residencyTurnOpen = false;
  let residencyCompacting = 0;
  let residencyActiveTask: string | null = null;
  let residencyInputAt: number | null = null;
  // How long a keyboard submission may take to start its turn before it is
  // taken for a command that starts none. The turn's own events end it sooner.
  const residencyInputWindowMs = 2000;
  const residencyOpenTools = new Set<string>();
  const residencyBump = () => { activityEpoch++; };
  const residencyInputPending = () => residencyInputAt !== null &&
    performance.now() - residencyInputAt < residencyInputWindowMs;
  const residencyWorkOpen = () => residencyAgentActive || residencyTurnOpen || residencyCompacting > 0 ||
    residencyOpenTools.size > 0 || residencyInputPending();
  // The completion template releases the task when a turn other than the
  // task's own takes over the owner.
  const residencyReleaseTask = () => { residencyActiveTask = null; };
  // The request anchor names the task a turn belongs to. Only a verified
  // dispatch sets it: the completion template binds the same line first, and
  // no keyboard input ever reaches here.
  const residencyTrackTask = (text: unknown) => {
    const match = /^CCB_REQ_ID:\s*(\S+)\s*$/.exec(String(text ?? "").split(/\r?\n/, 1)[0].trim());
    if (match) residencyActiveTask = match[1];
  };
  const residencySessionOnDisk = (path: string) => {
    try { return lstatSync(path).isFile(); } catch { return false; }
  };
  const residencyReceipt = (entry: any, customType: string, id: string, hash: string) =>
    entry.type === "custom_message" && entry.customType === customType && entry.details?.delivery_id === id &&
    entry.details?.body_sha256 === hash && typeof entry.content === "string" && replyHash(entry.content) === hash;
  // Every delivery admitted into this session must be receipted by its native
  // entry. Exit re-reads those receipts from the flushed file: memory is not
  // persistence.
  const residencyDeliveries = (ctx: any, sessionId: string) => {
    const matches: Record<string, any[]> = { "ccb-reply": [], "ccb-task": [] };
    const native = new Map<string, any[]>();
    let entries: any;
    try { entries = ctx.sessionManager?.getEntries?.(); } catch { return { reason: "unknown_state", matches }; }
    if (!Array.isArray(entries)) return { reason: "unknown_state", matches };
    for (const entry of entries) {
      const id = entry?.details?.delivery_id;
      if (entry?.type !== "custom_message" || typeof id !== "string") continue;
      const key = entry.customType + "\0" + id;
      if (!native.has(key)) native.set(key, []);
      native.get(key)!.push(entry);
    }
    let reason = "";
    for (const [key, attempt] of replyAttempts) {
      const [ingress, session, id] = JSON.parse(key);
      if (session !== sessionId) continue;
      const customType = ingress === "task" ? "ccb-task" : "ccb-reply";
      const receipt = (native.get(customType + "\0" + id) ?? [])
        .filter((entry: any) => residencyReceipt(entry, customType, id, attempt.hash));
      matches[customType].push(...receipt);
      reason ||= attempt.processing || (!attempt.failed && !receipt.length) ? "delivery_pending"
        : receipt.length ? "" : "delivery_unconfirmed";
    }
    return { reason, matches };
  };
  // One consistent observation of the live binding. ingress_ready is the
  // fresh-worker claim gate, the condition under which a first task is
  // admissible; it never implies idle, because a session that is not yet on
  // disk cannot be resumed after an exit.
  const residencyObserve = (exiting = residencyExiting) => {
    const ctx = editorContext;
    const sessionId = String(ctx?.sessionManager?.getSessionId?.() || "");
    const leaf = ctx?.sessionManager?.getLeafId?.();
    const file = ctx?.sessionManager?.getSessionFile?.();
    const sessionPath = typeof file === "string" && file
      ? residencyResolve(typeof ctx?.cwd === "string" && ctx.cwd ? ctx.cwd : process.cwd(), file) : null;
    const snapshot: any = { runtime_instance_id: runtimeInstanceId, session_id: sessionId, pid: process.pid,
      leaf_id: typeof leaf === "string" && leaf ? leaf : null,
      branch_id: runtimeInstanceId + ":" + historyGeneration, branch_generation: historyGeneration,
      session_path: sessionPath, activity_epoch: activityEpoch, residency_version: 1,
      ingress_ready: false, state: "blocked", reason: "unknown_state" };
    try {
      const idle = typeof ctx?.isIdle === "function" ? ctx.isIdle() : undefined;
      const pending = typeof ctx?.hasPendingMessages === "function" ? ctx.hasPendingMessages() : undefined;
      const gate = (): string => {
        if (!ctx || !sessionId) return "binding_unavailable";
        if (typeof pi.sendMessage !== "function" || typeof bindDispatchedInput !== "function") return "ingress_unavailable";
        if (idle !== true) return idle === false ? "native_busy" : "unknown_state";
        if (pending !== false) return pending === true ? "pending_messages" : "unknown_state";
        if (residencyAgentActive || residencyTurnOpen || residencyInputPending()) return "native_busy";
        if (residencyOpenTools.size) return "native_tool";
        if (residencyCompacting) return "background_work";
        if (typeof ctx.getAsyncJobSnapshot !== "function" || typeof ctx.getPendingToolApprovals !== "function" ||
            typeof ctx.getPendingPlanReview !== "function") return "unknown_state";
        const jobs = ctx.getAsyncJobSnapshot();
        if (!jobs || !Array.isArray(jobs.running)) return "unknown_state";
        if (jobs.running.length) return "background_work";
        const approvals = ctx.getPendingToolApprovals();
        if (!Array.isArray(approvals)) return "unknown_state";
        if (approvals.length || ctx.getPendingPlanReview() != null) return "interactive_wait";
        if (modelControlBusy) return "model_busy";
        if (ctx.hasUI !== true || typeof ctx.ui?.getEditorText !== "function") return "unknown_state";
        const draft = ctx.ui.getEditorText();
        return typeof draft !== "string" ? "unknown_state" : draft === "" ? "" : "editor_draft";
      };
      let reason = exiting ? "exit_in_progress" : gate();
      snapshot.ingress_ready = reason === "";
      if (!reason) {
        if (!sessionPath) reason = "session_path_unavailable";
        else if (!residencySessionOnDisk(sessionPath)) reason = "session_not_persisted";
        else if (!(typeof leaf === "string" && leaf)) reason = "unknown_state";
        else reason = residencyDeliveries(ctx, sessionId).reason;
      }
      snapshot.state = reason ? "blocked" : "idle";
      if (reason) snapshot.reason = reason; else delete snapshot.reason;
    } catch { snapshot.ingress_ready = false; }
    return snapshot;
  };
  const residencyMatches = (request: any, snapshot: any) =>
    request.session_id === snapshot.session_id && request.runtime_instance_id === snapshot.runtime_instance_id &&
    request.leaf_id === snapshot.leaf_id && request.branch_generation === snapshot.branch_generation &&
    request.activity_epoch === snapshot.activity_epoch;
  // Admission is serialized: the exit runs on the same tail as deliveries, so
  // none can be admitted between the recheck and the shutdown request. Once
  // accepted the owner refuses every later CCB mutation whatever happens. The
  // process leaves through the documented ctx.shutdown() only after this reply
  // is on the socket: a lost reply still exits, a refusal never does.
  const residencyExit = async (request: any) => {
    const ctx = editorContext;
    if (residencyExiting) {
      const { reason: _reason, ...current } = residencyObserve();
      return { ...current, state: "exiting" };
    }
    const snapshot = residencyObserve();
    if (snapshot.state !== "idle") return snapshot;
    if (!residencyMatches(request, snapshot)) return { ...snapshot, state: "blocked", reason: "snapshot_conflict" };
    if (typeof ctx.shutdown !== "function") return { ...snapshot, state: "blocked", reason: "shutdown_unavailable" };
    residencyExiting = true;
    try { if (typeof ctx.sessionManager.flush === "function") await ctx.sessionManager.flush(); }
    catch { residencyExiting = false; return { ...snapshot, state: "blocked", reason: "session_flush_failed" }; }
    const fresh = residencyObserve(false);
    let reason = fresh.state === "idle" ? "" : fresh.reason;
    if (!reason && (editorContext !== ctx || !residencyMatches(request, fresh))) reason = "snapshot_conflict";
    for (const customType of ["ccb-reply", "ccb-task"]) {
      if (reason) break;
      const receipt = residencyDeliveries(ctx, fresh.session_id).matches[customType];
      if (!receipt.length) continue;
      try { if (!await replyOnDisk(fresh.session_path, receipt, customType)) reason = "delivery_unconfirmed"; }
      catch { reason = "delivery_unconfirmed"; }
    }
    // The receipt read yielded: observe once more, so the shutdown request
    // never follows a state this reply does not describe.
    const last = residencyObserve(false);
    if (!reason && last.state !== "idle") reason = last.reason;
    if (!reason && (editorContext !== ctx || !residencyMatches(request, last))) reason = "snapshot_conflict";
    if (reason) { residencyExiting = false; return { ...last, state: "blocked", reason }; }
    return { ...last, ingress_ready: false, state: "exiting",
      [residencyExitAction]: () => { try { ctx.shutdown(); } catch { residencyExiting = false; } } };
  };
  // Aborts only the running turn of the task a verified dispatch named, so a
  // stale cancel never stops a newer task or a keyboard turn; an idle owner
  // has nothing to abort.
  const residencyCancel = (request: any) => {
    const { state: _state, reason: _reason, ...base } = residencyObserve();
    if (residencyExiting) return { ...base, state: "blocked", reason: "exit_in_progress" };
    const ctx = editorContext;
    if (!ctx || request.runtime_instance_id !== runtimeInstanceId || request.session_id !== base.session_id)
      return { ...base, state: "blocked", reason: "binding_changed" };
    if (typeof request.request_id !== "string" || !request.request_id || request.request_id.length > 80)
      return { ...base, state: "blocked", reason: "invalid_request_id" };
    if (typeof ctx.abort !== "function") return { ...base, state: "blocked", reason: "abort_unavailable" };
    let idle: unknown;
    try { idle = ctx.isIdle(); } catch { idle = undefined; }
    if (idle !== false) return { ...base, state: "blocked", reason: idle === true ? "no_active_task" : "unknown_state" };
    if (residencyActiveTask !== request.request_id)
      return { ...base, state: "blocked", reason: residencyActiveTask === null ? "no_active_task" : "task_mismatch" };
    try { ctx.abort(); } catch { return { ...base, state: "blocked", reason: "abort_failed" }; }
    return { ...base, state: "abort_requested" };
  };
  if (editorPath) {
    // Every input, work, turn, tool or branch transition invalidates a probe:
    // the controller compares epochs, never its own clock, to detect activity.
    for (const event of ["input", "before_agent_start", "session_before_tree", "session_compact", "session_stop",
        "auto_retry_start", "auto_retry_end", "tool_approval_requested", "tool_approval_resolved",
        "plan_review_requested", "plan_review_resolved"])
      pi.on(event, async () => { residencyBump(); });
    // A rebound session abandons the work tracked for the previous one.
    for (const event of ["session_start", "session_switch", "session_branch", "session_tree", "session_clear"])
      pi.on(event, async () => {
        residencyBump(); residencyAgentActive = false; residencyTurnOpen = false; residencyCompacting = 0;
        residencyOpenTools.clear(); residencyActiveTask = null; residencyInputAt = null;
      });
    // OMP emits input for every keyboard submission, a command included, before
    // it decides whether a turn starts at all. Nothing may be admitted, changed
    // or exited over that submission until its turn has started or its start
    // has plainly passed. It names no task.
    pi.on("input", async () => { residencyInputAt = performance.now(); });
    pi.on("agent_start", async () => {
      residencyBump(); residencyAgentActive = true; residencyTurnOpen = false; residencyCompacting = 0;
      residencyOpenTools.clear(); residencyInputAt = null;
    });
    pi.on("agent_end", async (event: any) => {
      residencyBump(); residencyInputAt = null;
      const last = Array.isArray(event?.messages)
        ? event.messages.findLast((message: any) => message?.role === "assistant") : undefined;
      // A settle that announces a continuation, or ends on a tool call, is no
      // terminal settle: the run stays active until a later clean settle.
      residencyAgentActive = event?.willContinue === true || event?.awaitingAsyncWork === true ||
        ["tool_use", "toolUse"].includes(last?.stopReason ?? last?.stop_reason);
      if (!residencyAgentActive) {
        residencyOpenTools.clear(); residencyTurnOpen = false; residencyActiveTask = null;
      }
    });
    pi.on("turn_start", async () => { residencyBump(); residencyTurnOpen = true; });
    pi.on("turn_end", async () => { residencyBump(); residencyTurnOpen = false; });
    pi.on("tool_execution_start", async (event: any) => {
      residencyBump(); residencyOpenTools.add(typeof event?.toolCallId === "string" ? event.toolCallId : "?");
    });
    pi.on("tool_execution_end", async (event: any) => {
      residencyBump(); if (typeof event?.toolCallId === "string") residencyOpenTools.delete(event.toolCallId);
    });
    pi.on("auto_compaction_start", async () => { residencyBump(); residencyCompacting++; });
    pi.on("auto_compaction_end", async () => { residencyBump(); residencyCompacting = Math.max(0, residencyCompacting - 1); });
  }
  const modelSnapshot = (ctx: any) => {
    const available = ctx.modelRegistry?.getAvailable?.();
    if (!Array.isArray(available) || available.length > 4096)
      return { error: "OMP model registry unavailable", status_code: 503 };
    // Matches pi-catalog/model-thinking.getSupportedEfforts: a reasoning
    // model without baked thinking metadata has no controllable effort ladder.
    const efforts = (model: any) => model?.reasoning
      ? ["off", ...(Array.isArray(model.thinking?.efforts) ? model.thinking.efforts : [])].filter((value: any) =>
          ["off", "minimal", "low", "medium", "high", "xhigh", "max"].includes(value)) : ["off"];
    const model = ctx.model ? { provider: String(ctx.model.provider), id: String(ctx.model.id) } : null;
    const thinking = pi.getThinkingLevel?.() ?? "off";
    const entries = ctx.sessionManager?.getEntries?.() ?? [];
    const lastChange = entries.findLast((entry: any) => entry.type === "model_change" || entry.type === "thinking_level_change");
    return {
      runtime_instance_id: runtimeInstanceId,
      session_id: String(ctx.sessionManager?.getSessionId?.() || ""),
      model, thinking_level: thinking,
      model_revision: Buffer.from(JSON.stringify([runtimeInstanceId, ctx.sessionManager?.getSessionId?.(), lastChange?.id ?? null, model, thinking])).toString("base64url"),
      models: available.map((item: any) => ({ provider: String(item.provider), id: String(item.id),
        name: String(item.name || item.id), reasoning_levels: efforts(item) })),
    };
  };
  let installedDraft = "";
  const editorReply = async (request: any) => {
    const operation = request?.operation;
    const workerControl = workerNonce && request?.worker_nonce === workerNonce &&
      ["residency_probe", "residency_exit", "residency_cancel"].includes(operation);
    const interactiveControl = !workerNonce &&
      ["interactive_probe", "interactive_exit", "interactive_install_draft"].includes(operation);
    if (workerControl || interactiveControl) {
      // Once an exit is accepted nothing can be admitted, so reads answer at
      // once instead of waiting behind a slow flush; a repeated exit still
      // waits for the first one and reports how it ended.
      const exiting = operation === "residency_exit" || operation === "interactive_exit";
      const queued = !residencyExiting || exiting;
      const result = (queued ? replyAdmission : Promise.resolve()).then(() => {
        if (request.actor !== actor || request.launch_session_id !== launchSessionId)
          return { runtime_instance_id: runtimeInstanceId,
            session_id: String(editorContext?.sessionManager?.getSessionId?.() || ""),
            state: "unknown", reason: "residency_binding_unavailable" };
        if (operation === "interactive_install_draft") {
          const current = residencyObserve();
          const ctx = editorContext;
          if (current.session_id !== request.session_id || current.runtime_instance_id !== request.runtime_instance_id ||
              current.leaf_id !== request.leaf_id || (current.reason && current.reason !== "editor_draft") ||
              typeof request.draft !== "string" || ctx?.ui?.getEditorText() !== installedDraft ||
              typeof ctx.ui.setEditorText !== "function") {
            return { ...current, state: "blocked", reason: current.reason ?? "draft_conflict" };
          }
          if (request.draft !== installedDraft) {
            ctx.ui.setEditorText(request.draft);
            installedDraft = request.draft;
            residencyBump();
          }
          return { ...current, state: "draft_installed" };
        }
        return exiting ? residencyExit(request)
          : operation === "residency_cancel" ? residencyCancel(request) : residencyObserve();
      });
      if (queued) replyAdmission = result.then(() => {}, () => {});
      return await result;
    }
    if (["reply_capabilities", "reply_deliver", "reply_status", "task_capabilities", "task_deliver", "task_status"].includes(request?.operation)) {
      const task = request.operation.startsWith("task_");
      const normalized = { ...request, operation: request.operation.replace(/^task_/, "reply_") };
      const result = replyAdmission.then(() => replyOperation(normalized, task));
      replyAdmission = result.then(() => {}, () => {});
      return await result;
    }
    const ctx = editorContext;
    const sessionId = String(ctx?.sessionManager?.getSessionId?.() || "");
    const base = { runtime_instance_id: runtimeInstanceId, session_id: sessionId, pid: process.pid,
      leaf_id: ctx?.sessionManager?.getLeafId?.() ?? null,
      branch_id: runtimeInstanceId + ":" + historyGeneration, branch_generation: historyGeneration };
    if (request?.actor !== actor || request?.launch_session_id !== launchSessionId ||
        !ctx?.hasUI || typeof ctx.ui?.getEditorText !== "function" ||
        typeof ctx.ui?.setEditorText !== "function" || typeof ctx.isIdle !== "function") {
      return { ...base, state: "unknown", reason: "editor_binding_unavailable" };
    }
    if (["ancestry_page", "history_page"].includes(request.operation)) return historyPage(request, ctx, base);
    if (request.operation === "inspect") return { ...base,
      task_ingress_version: typeof pi.sendMessage === "function" && typeof bindDispatchedInput === "function" && typeof ctx.hasPendingMessages === "function" ? 1 : 0,
      state: ctx.isIdle() && !ctx.hasPendingMessages?.() ? (ctx.ui.getEditorText() === "" ? "empty" : "nonempty") : "unknown",
      ...(!ctx.isIdle() || ctx.hasPendingMessages?.() ? { reason: "provider_busy" } : {}), status_bar: nativeStatus(ctx, sessionId) };
    if (request.operation === "models") return { ...base, ...modelSnapshot(ctx) };
    if (request.operation === "set_model") {
      const current = modelSnapshot(ctx);
      const signature = JSON.stringify([request.model, request.thinking, request.session_id,
        request.runtime_instance_id, request.expected_model, request.expected_thinking, request.expected_model_revision]);
      const key = request.idempotency_key;
      if (typeof key !== "string" || !key || key.length > 256)
        return { ...base, error: "Invalid OMP model request", status_code: 409 };
      const previous = modelAttempts.get(key);
      if (previous) return previous.signature === signature ? await previous.result
        : { ...base, error: "OMP model idempotency conflict", status_code: 409 };
      if (current.error) return { ...base, ...current };
      if (residencyExiting || modelControlBusy || modelAttempts.size >= 256 || residencyWorkOpen() ||
          !ctx.isIdle() || ctx.hasPendingMessages?.() || ctx.ui.getEditorText() !== "")
        return { ...base, error: "OMP owner busy or editor draft pending", status_code: 409 };
      if (request.runtime_instance_id !== runtimeInstanceId || request.session_id !== sessionId ||
          request.expected_model?.provider !== current.model?.provider || request.expected_model?.id !== current.model?.id ||
          request.expected_thinking !== current.thinking_level ||
          typeof request.expected_model_revision !== "string" || request.expected_model_revision !== current.model_revision)
        return { ...base, error: "OMP model state changed; refresh", status_code: 409 };
      const target = ctx.modelRegistry.getAvailable().find((item: any) =>
        item.provider === request.model?.provider && item.id === request.model?.id);
      const row = current.models.find((item: any) => item.provider === target?.provider && item.id === target?.id);
      if (!target || (request.thinking != null && !row.reasoning_levels.includes(request.thinking)))
        return { ...base, error: "OMP model or reasoning level unavailable", status_code: 409 };
      modelControlBusy = true;
      const result = Promise.resolve().then(async () => {
        try {
          const fresh = modelSnapshot(ctx);
          if (editorContext !== ctx || ctx.sessionManager?.getSessionId?.() !== sessionId ||
              residencyWorkOpen() || !ctx.isIdle() || ctx.hasPendingMessages?.() || ctx.ui.getEditorText() !== "" ||
              fresh.model_revision !== request.expected_model_revision)
            return { ...base, error: "OMP model state changed; refresh", status_code: 409 };
          // Only the documented native model APIs; no command or model prompt.
          if (!await pi.setModel(target)) return { ...base, error: "OMP model authentication unavailable", status_code: 409 };
          if (editorContext !== ctx || ctx.sessionManager?.getSessionId?.() !== sessionId || residencyWorkOpen() ||
              !ctx.isIdle() || ctx.hasPendingMessages?.() || ctx.ui.getEditorText() !== "" ||
              ctx.model?.provider !== target.provider || ctx.model?.id !== target.id)
            return { ...base, error: "OMP model change raced owner; refresh", status_code: 502 };
          if (request.thinking != null) pi.setThinkingLevel(request.thinking);
          return { ...base, ...modelSnapshot(ctx) };
        } catch {
          return { ...base, error: "OMP model change unknown; refresh without replay", status_code: 502 };
        } finally { modelControlBusy = false; }
      });
      modelAttempts.set(key, { signature, result });
      return await result;
    }
    if (!ctx.isIdle() || ctx.hasPendingMessages?.()) return { ...base, state: "unknown", reason: "provider_busy" };
    if (request.operation === "clear") {
      if (residencyExiting) return { ...base, state: "unknown", reason: "owner_exiting" };
      // A worker's editor is the keyboard's: the generic draft guard must not
      // erase what a person typed there.
      if (workerNonce) return { ...base, state: "unknown", reason: "worker_draft_protected" };
      if (request.runtime_instance_id !== runtimeInstanceId || request.session_id !== sessionId)
        return { ...base, state: "unknown", reason: "editor_binding_changed" };
      ctx.ui.setEditorText("");
    } else if (request.operation !== "inspect") {
      return { ...base, state: "unknown", reason: "unsupported_operation" };
    }
    // Never expose draft contents, even to the CCB daemon or its logs.
    return { ...base, state: ctx.ui.getEditorText() === "" ? "empty" : "nonempty" };
  };
  // Light idle tier: one cooperative Bun heap collection after sustained verified
  // idle. An episode opens when the agent loop stops or the session is (re)bound
  // and closes at the next agent_start or shutdown, so a resting runtime is
  // collected once per episode and never polled. Opening one also lets the
  // chunked-record cache go before the sustained idle: signed cursors and records
  // never depended on it and it is re-serialized on demand. The unref'd timer
  // captures no session context; the gates demand affirmative native evidence at
  // fire time, and anything unknown spends the episode without a retry.
  // CCB_OMP_IDLE_GC_SECONDS: a non-positive value opts out, a non-numeric one
  // uses the default and every other value is clamped, so it cannot thrash.
  const idleGcSetting = (process.env.CCB_OMP_IDLE_GC_SECONDS || "").trim();
  const idleGcMs = (!idleGcSetting ? 300 : Number(idleGcSetting) <= 0 ? 0
    : Math.min(Math.max(Number(idleGcSetting) || 300, 10), 86400)) * 1000;
  let idleGcTimer: ReturnType<typeof setTimeout> | null = null;
  const idleGcCancel = () => {
    if (idleGcTimer === null) return;
    clearTimeout(idleGcTimer); idleGcTimer = null;
  };
  const idleGcArm = () => {
    idleGcCancel();
    if (!idleGcMs || typeof Bun === "undefined" || typeof Bun.gc !== "function") return;
    historySerialized = null;
    idleGcTimer = setTimeout(() => {
      idleGcTimer = null;
      // Instrumentation must never end the session: an unknown state skips the collection.
      try {
        const ctx = editorContext;
        if (!ctx || modelControlBusy || ctx.isIdle?.() !== true || ctx.hasPendingMessages?.() !== false ||
            (ctx.hasUI !== false && (ctx.hasUI !== true || typeof ctx.ui?.getEditorText !== "function" ||
             ctx.ui.getEditorText() !== ""))) return;
        Bun.gc(true);
      } catch {}
    }, idleGcMs);
    idleGcTimer.unref();
  };
  pi.on("session_start", async (_event: any, ctx: any) => {
    historyGeneration++;
    historySerialized = null;
    resetNativeStatus();
    editorContext = ctx;
    idleGcArm();
    if (!editorPath || editorServer) return;
    // A killed process leaves its socket behind. Only remove an unchanged,
    // same-owner socket that explicitly refuses connections; never displace
    // a live bridge or a file/symlink at the configured path.
    try {
      const before = lstatSync(editorPath);
      if (!before.isSocket() || before.uid !== process.getuid?.()) return;
      const stale = await new Promise<boolean>((resolve) => {
        const probe = createConnection(editorPath);
        probe.setTimeout(500, () => { probe.destroy(); resolve(false); });
        probe.once("connect", () => { probe.destroy(); resolve(false); });
        // Bun 1.3 reports ENOENT for an existing abandoned Unix socket,
        // where Node reports ECONNREFUSED. Recheck inode/owner below before
        // unlinking; neither error permits replacing a live or changed path.
        probe.once("error", (error: any) => {
          probe.destroy();
          resolve(error.code === "ECONNREFUSED" || error.code === "ENOENT");
        });
      });
      if (!stale) return;
      const after = lstatSync(editorPath);
      if (!after.isSocket() || after.uid !== before.uid ||
          after.ino !== before.ino || after.dev !== before.dev) return;
      unlinkSync(editorPath);
    } catch (error: any) {
      if (error.code !== "ENOENT") return;
    }
    const server = createServer((client) => {
      const chunks: Buffer[] = [];
      let inputBytes = 0;
      let handled = false;
      client.setTimeout(1000, () => client.destroy());
      client.on("error", () => {});
      client.on("data", async (chunk) => {
        if (handled) return;
        chunks.push(chunk);
        inputBytes += chunk.length;
        if (inputBytes > 300 * 1024) { handled = true; client.destroy(); return; }
        if (!chunk.includes(10)) return;
        const input = Buffer.concat(chunks).toString("utf8");
        handled = true;
        let reply: any;
        try { reply = await editorReply(JSON.parse(input)); }
        catch {
          reply = { state: "unknown", reason: "editor_error", runtime_instance_id: runtimeInstanceId,
            session_id: String(editorContext?.sessionManager?.getSessionId?.() || "") };
        }
        // An accepted exit must not depend on its reply write succeeding.
        try { client.end(JSON.stringify(reply) + "\n"); } catch {}
        const exit = reply?.[residencyExitAction];
        if (typeof exit === "function") exit();
      });
    });
    server.on("error", () => {});
    server.listen(editorPath, () => { try { chmodSync(editorPath, 0o600); } catch {} });
    server.unref();
    editorServer = server;
  });
  for (const event of ["session_switch", "session_branch", "session_tree"] as const)
    pi.on(event, async (_event: any, ctx: any) => { historyGeneration++; historySerialized = null; resetNativeStatus(); editorContext = ctx; idleGcArm(); });
  pi.on("session_shutdown", async () => { historyGeneration++; historySerialized = null; resetNativeStatus(); editorContext = null; editorServer?.close(); idleGcCancel(); });
'''
