/**
 * ccb control extension for a resident interactive Pi (0.73.1).
 *
 * The driver starts the real TUI with `--extension <this file>` and one end of
 * a private socketpair as fd 3, named by CCB_PI_CONTROL_FD. The variable is
 * removed while the module loads. Newline delimited JSON, one request per
 * line, reusing the rpc-mode schema:
 *
 *   {"type":"get_state","id":"7"}              -> response, data below
 *   {"type":"prompt","id":"8","message":".."}  -> response once the agent run
 *                                                 started, else success:false
 *   {"type":"abort","id":"9"}                  -> response; only a run the
 *                                                 mailbox started is aborted
 *   {"type":"shutdown","id":"10"}              -> response, then ctx.shutdown()
 *                                                 when truly idle, else refused
 *
 * A refusal is {success:false, error:"snake_case", detail?}. get_state data:
 * sessionId, sessionFile, isStreaming, isCompacting, pendingMessageCount (0 or
 * 1), messageCount, editorBusy (unsent text), busy ("" or why a prompt or a
 * shutdown would wait: dialog, bash_running, ui_unknown) and activity, a
 * generation that changes on key input and on every agent_end, never on a poll.
 *
 * Events keep the rpc names: agent_start, agent_end, tool_execution_start,
 * tool_execution_end, compaction_start, compaction_end, auto_retry_start,
 * auto_retry_end, each with origin "mailbox" or "local"; only a mailbox
 * agent_end carries messages. `exiting` precedes a cooperative exit and
 * `session_changed` means the bound session was replaced: fail closed.
 *
 * pi.sendUserMessage returns nothing and Pi's own rejection of a prompt is
 * not reported, so a mailbox task is driven by events alone: the preflight is
 * repeated here, acceptance is the run's agent_start, and the task is over at
 * its first agent_end that Pi does not follow by another run within GRACE_MS.
 *
 * A request that arrives before session_start is queued and not answered, so
 * no state is reported before the editor exists. The channel lives on
 * globalThis because /reload evaluates this module again and calls the
 * factory for the new runtime. /new, /resume, /fork, /clone, /import and tree
 * navigation are cancelled: the session belongs to ccb. An in-process child
 * session loads this extension too and stays inert.
 *
 * Fail closed: Pi shows a dialog or selector by replacing the editor and
 * focusing it, so prompt and shutdown wait unless the input editor has focus
 * and no overlay is up, and while a `!command` still has its shell. An
 * external editor (app.editor.external) blocks Pi's event loop, so nothing is
 * answered meanwhile. The extension API reports neither the end of a failed
 * compaction nor of a cancelled retry: both end on their timers. A mailbox
 * task is the single writer: until it is over, block submission before the
 * native editor clears the draft or queues it for a retry.
 */
import { createServer, Socket, type Server } from "node:net";
import { AsyncLocalStorage } from "node:async_hooks";
import { randomUUID } from "node:crypto";
import { getKeybindings, matchesKey } from "@mariozechner/pi-tui";
import { persistEmptyJournal } from "./pi_empty_journal.js";

const FD_ENV = "CCB_PI_CONTROL_FD";
const PANE_SOCKET_ENV = "CCB_PI_RESIDENCY_SOCKET";
const CHANNEL = Symbol.for("ccb.residency.pi_native");
const MAX_LINE = 8 * 1024 * 1024;
const COMPACTION_STALE_MS = 15 * 60 * 1000;
/** Covers Pi's default 2 s, 4 s and 8 s retry delays. */
const GRACE_MS = 10 * 1000;

/** The slice of the Pi extension API this file uses, as 0.73.1 provides it. */
type Tui = { hasOverlay(): boolean; children: unknown[] };
type Editor = { focused: boolean; getText(): string };
type Ui = {
  notify(message: string, type?: "info" | "warning" | "error"): void;
  onTerminalInput(handler: (data: string) => { consume?: boolean } | undefined): () => void;
  getEditorText(): string;
  setEditorText(text: string): void;
  setWidget(key: string, content: (tui: Tui) => { render(): string[]; invalidate(): void }, options?: { placement?: "aboveEditor" | "belowEditor" }): void;
};
type Ctx = {
  hasUI: boolean;
  ui: Ui;
  sessionManager: {
    getSessionId(): string;
    getSessionFile(): string | undefined;
    getLeafId(): string | null;
    buildSessionContext(): { messages: unknown[] };
  };
  model: unknown;
  modelRegistry: { hasConfiguredAuth(model: unknown): boolean };
  isIdle(): boolean;
  hasPendingMessages(): boolean;
  abort(): void;
  shutdown(): void;
};
type Pi = {
  on(event: string, handler: (event: never, ctx: Ctx) => unknown): void;
  /** Returns nothing; the run it may start is observed through events only. */
  sendUserMessage(content: string): void;
};
type Mailbox = { id: unknown; token: symbol; accepted: boolean; abortIds: unknown[] };
type Channel = {
  socket: Socket | null;
  rest: string;
  queued: string[];
  sessionFile: string;
  owner: ((line: string) => void) | null;
  activity: number;
  panePath: string;
  paneOwner: ((socket: Socket, line: string) => void) | null;
  paneServer: Server | null;
  instance: string;
};

const fdText = process.env[FD_ENV];
const panePath = process.env[PANE_SOCKET_ENV] ?? "";
delete process.env[FD_ENV];
delete process.env[PANE_SOCKET_ENV];

function openChannel(): Channel | null {
  // Only this module writes that symbol, and always a Channel.
  const existing = Reflect.get(globalThis, CHANNEL) as Channel | undefined;
  if (existing) return existing;
  const fd = fdText && /^\d+$/.test(fdText) && Number(fdText) >= 3 ? Number(fdText) : null;
  if (fd === null && !panePath) return null;
  const channel: Channel = {
    socket: null, rest: "", queued: [], sessionFile: "", owner: null, activity: 0,
    panePath: fd === null ? panePath : "", paneOwner: null, paneServer: null, instance: randomUUID(),
  };
  try {
    if (fd !== null) {
      const socket = new Socket({ fd, readable: true, writable: true });
      channel.socket = socket;
      socket.setEncoding("utf8");
      socket.on("data", (text: string) => receive(channel, text));
      socket.on("error", () => close(channel));
      socket.on("close", () => close(channel));
      socket.unref();
    }
  } catch {
    return null;
  }
  Reflect.set(globalThis, CHANNEL, channel, globalThis);
  return channel;
}

function openPaneServer(channel: Channel): void {
  if (!channel.panePath || channel.paneServer) return;
  const server = createServer((socket) => {
    let buffer = "";
    socket.setEncoding("utf8");
    socket.setTimeout(2000, () => socket.destroy());
    socket.on("error", () => socket.destroy());
    socket.on("data", (data: string) => {
      buffer += data;
      if (buffer.length > MAX_LINE) return socket.destroy();
      const end = buffer.indexOf("\n");
      if (end < 0) return;
      socket.pause();
      if (channel.paneOwner) channel.paneOwner(socket, buffer.slice(0, end));
      else socket.end();
    });
  });
  server.on("error", () => { channel.paneServer = null; });
  server.listen(channel.panePath, () => server.unref());
  channel.paneServer = server;
}

function receive(channel: Channel, text: string): void {
  channel.rest += text;
  if (channel.rest.length > MAX_LINE) {
    close(channel);
    return;
  }
  let index = channel.rest.indexOf("\n");
  while (index !== -1) {
    const line = channel.rest.slice(0, index);
    channel.rest = channel.rest.slice(index + 1);
    const owner = channel.owner;
    if (owner) owner(line);
    else channel.queued.push(line);
    index = channel.rest.indexOf("\n");
  }
}

function close(channel: Channel): void {
  const socket = channel.socket;
  channel.socket = null;
  channel.rest = "";
  channel.queued = [];
  if (socket) socket.destroy();
}

function send(channel: Channel, message: unknown, done?: () => void): void {
  const socket = channel.socket;
  if (!socket) {
    if (done) done();
    return;
  }
  socket.write(JSON.stringify(message) + "\n", () => {
    if (done) done();
  });
}

/** Never forward tool results, prompts, thinking, error details or provider metadata. */
function reply(messages: unknown[]) {
  for (let i = messages.length - 1; i >= 0; i--) {
    const message = messages[i];
    if (!message || typeof message !== "object" || !("role" in message) || message.role !== "assistant") continue;
    const content = [];
    if ("content" in message && Array.isArray(message.content)) {
      for (const part of message.content) {
        if (part?.type === "text" && typeof part.text === "string") content.push({ type: "text", text: part.text });
      }
    }
    const stopReason = "stopReason" in message && typeof message.stopReason === "string" ? message.stopReason : "error";
    return [{ role: "assistant", stopReason, content }];
  }
  return [];
}

/** Pi retries a run whose last assistant message ended in an error. */
function failedRun(messages: unknown): boolean {
  if (!Array.isArray(messages)) return false;
  const list: unknown[] = messages;
  for (let index = list.length - 1; index >= 0; index--) {
    const entry: unknown = list[index];
    if (typeof entry === "object" && entry !== null && "role" in entry && entry.role === "assistant") {
      return "stopReason" in entry && entry.stopReason === "error";
    }
  }
  return false;
}

const isEditor = (value: unknown): value is Editor =>
  typeof value === "object" && value !== null && "focused" in value && value.focused === true
  && "getText" in value && typeof value.getText === "function";

/** The input editor while it has focus: Pi mounts it directly inside one of the TUI's top-level containers. */
function focusedEditor(containers: readonly unknown[]): Editor | null {
  for (const container of containers) {
    const children: unknown = typeof container === "object" && container !== null && "children" in container
      ? container.children
      : null;
    if (!Array.isArray(children)) continue;
    for (const child of children) {
      if (isEditor(child)) return child;
    }
  }
  return null;
}

export default function ccbPiNative(pi: Pi): void {
  const channel = openChannel();
  if (!channel) return;

  // Null until session_start binds this runtime: every handler is inert before that.
  let ctx: Ctx | null = null;
  let tui: Tui | null = null;
  let editor: Editor | null = null;
  let exiting = "user";
  let paneExiting = false;
  let installedDraft = '';
  let sessionId = "";
  let sessionFile = "";
  let mailbox: Mailbox | null = null;
  let held: unknown[] | null = null;
  // Pi awaits its input hooks and preflight before before_agent_start. Carry an
  // opaque identity across those awaits, never match by the user's text.
  const dispatch = new AsyncLocalStorage<symbol>();
  let starting: symbol | "local" | undefined;
  let runOrigin = "local";
  let compacting = false;
  let compactionTimer: NodeJS.Timeout | undefined;
  let retrying = false;
  let acceptTimer: NodeJS.Timeout | undefined;
  let retryTimer: NodeJS.Timeout | undefined;
  let bashShells = -1; // Child processes alive when the current !command began; -1 when none is followed.

  const live = (): boolean => ctx !== null;

  const respond = (id: unknown, command: string, data?: unknown, error?: string): void => {
    const response: Record<string, unknown> = { id, type: "response", command };
    if (error === undefined) {
      response.success = true;
      if (data !== undefined) response.data = data;
    } else {
      Object.assign(response, { success: false, error });
    }
    send(channel, response);
  };

  /** The mailbox task is over: its last agent_end goes out and the editor is handed back. */
  const finish = (messages: unknown[]): void => {
    const task = mailbox;
    if (!task?.accepted) return;
    held = null;
    mailbox = null;
    clearTimeout(acceptTimer);
    acceptTimer = undefined;
    runOrigin = "local";
    send(channel, { type: "agent_end", origin: "mailbox", messages: task.abortIds.length ? [] : reply(messages) });
    for (const id of task.abortIds) respond(id, "abort");
  };

  const endRetry = (): void => {
    clearTimeout(retryTimer);
    retryTimer = undefined;
    if (!retrying) return;
    retrying = false;
    send(channel, { type: "auto_retry_end", origin: runOrigin });
  };

  const armRetry = (): void => {
    clearTimeout(retryTimer);
    retryTimer = undefined;
    if (compacting) return; // A compact-and-retry resumes when the compaction ends.
    retryTimer = setTimeout(() => {
      endRetry(); // No run followed: the held agent_end is the final one.
      if (held !== null) finish(held);
    }, GRACE_MS);
    retryTimer.unref();
  };

  const startRetry = (): void => {
    retrying = true;
    send(channel, { type: "auto_retry_start", origin: runOrigin });
    armRetry();
  };

  /** Gives the dispatched prompt up to GRACE_MS to start its run. */
  const expectRun = (): void => {
    clearTimeout(acceptTimer);
    acceptTimer = undefined;
    if (compacting) return; // Pi may compact before the run; that resumes when the compaction ends.
    acceptTimer = setTimeout(() => {
      const task = mailbox;
      if (task === null || task.accepted) return;
      // Silence is not proof of nondelivery. Never drop a pending cancel or
      // let it apply to another request while Pi is still in preflight.
      if (task.abortIds.length) return;
      mailbox = null;
      respond(task.id, "prompt", undefined, "no_agent_turn");
    }, GRACE_MS);
    acceptTimer.unref();
  };

  const setCompacting = (value: boolean): void => {
    if (compacting === value) return;
    clearTimeout(compactionTimer);
    compactionTimer = undefined;
    compacting = value;
    send(channel, { type: value ? "compaction_start" : "compaction_end", origin: runOrigin });
    if (value) {
      clearTimeout(retryTimer); // Neither grace runs while Pi is compacting.
      retryTimer = undefined;
      clearTimeout(acceptTimer);
      acceptTimer = undefined;
      compactionTimer = setTimeout(() => setCompacting(false), COMPACTION_STALE_MS);
      compactionTimer.unref();
      return;
    }
    if (retrying) armRetry();
    const task = mailbox;
    if (task !== null && !task.accepted) expectRun();
  };

  /** "" while the input editor has focus; Pi puts a dialog or selector in its place and focuses that. */
  const uiBusy = (): string => {
    if (tui === null) return "ui_unknown";
    if (tui.hasOverlay()) return "dialog";
    if (editor === null) editor = focusedEditor(tui.children);
    return editor !== null && editor.focused === true ? "" : "dialog";
  };

  /** Pi reports a `!command` when it starts only; it is over once the child count is back to that start. */
  const bashRunning = (): boolean => {
    if (bashShells < 0) return false;
    const running = process.getActiveResourcesInfo().filter((kind) => kind === "ProcessWrap").length;
    if (running <= bashShells) bashShells = -1;
    return bashShells >= 0;
  };

  const state = (context: Ctx): Record<string, unknown> => ({
    sessionId: context.sessionManager.getSessionId(),
    sessionFile: context.sessionManager.getSessionFile(),
    isStreaming: !context.isIdle(),
    isCompacting: compacting,
    pendingMessageCount: context.hasPendingMessages() ? 1 : 0,
    messageCount: context.sessionManager.buildSessionContext().messages.length,
    editorBusy: context.ui.getEditorText().length > 0,
    busy: uiBusy() || (bashRunning() ? "bash_running" : mailbox ? "prompt_in_flight" : retrying ? "retry_pending" : ""),
    activity: channel.activity,
  });

  /** Why a prompt or a shutdown must wait; "" when nothing holds the session. */
  const refusal = (context: Ctx, mode: "prompt" | "shutdown"): string => {
    if (!context.isIdle()) return "agent_streaming";
    if (compacting) return "agent_compacting";
    if (retrying) return "retry_pending";
    if (context.hasPendingMessages()) return "queued_messages";
    const ui = uiBusy();
    if (ui !== "") return ui;
    if (bashRunning()) return "bash_running";
    if (mode === "shutdown" && mailbox !== null) return "prompt_in_flight";
    if (context.ui.getEditorText().length > 0) return "draft_pending";
    return "";
  };

  const prompt = (id: unknown, message: unknown, context: Ctx): void => {
    if (mailbox !== null) {
      respond(id, "prompt", undefined, "prompt_in_flight");
      return;
    }
    if (typeof message !== "string" || message.trim() === "") {
      respond(id, "prompt", undefined, "empty_message");
      return;
    }
    const why = refusal(context, "prompt");
    if (why) {
      respond(id, "prompt", undefined, why);
      return;
    }
    // Pi refuses a prompt without a model or credentials without telling extensions.
    if (context.model === undefined || context.model === null) {
      respond(id, "prompt", undefined, "no_model");
      return;
    }
    if (!context.modelRegistry.hasConfiguredAuth(context.model)) {
      respond(id, "prompt", undefined, "no_auth");
      return;
    }
    channel.activity += 1;
    const token = Symbol();
    mailbox = { id, token, accepted: false, abortIds: [] };
    expectRun();
    try {
      dispatch.run(token, () => pi.sendUserMessage(message));
    } catch {
      mailbox = null;
      clearTimeout(acceptTimer);
      acceptTimer = undefined;
      respond(id, "prompt", undefined, "prompt_rejected");
    }
  };

  /** The driver cancels its task. Only a run the mailbox started is ever aborted. */
  const abort = (id: unknown, context: Ctx): void => {
    const task = mailbox;
    if (task === null) {
      respond(id, "abort"); // A late cancel never reaches a run the user started.
      return;
    }
    task.abortIds.push(id);
    if (!task.accepted || runOrigin !== "mailbox") return;
    if (held !== null) {
      // During overflow compaction abort() cannot prevent a continuation.
      // Keep ownership and cancel that run at agent_start instead.
      if (compacting || !context.isIdle()) return;
      context.abort(); // Pi cancels the retry sleep synchronously.
      endRetry();
      finish(held);
    } else if (!context.isIdle()) {
      context.abort(); // finish() acknowledges only after the verified agent_end.
    }
  };

  const shutdown = (id: unknown, context: Ctx): void => {
    const why = refusal(context, "shutdown");
    if (why) {
      respond(id, "shutdown", undefined, why);
      return;
    }
    exiting = "shutdown";
    send(channel, { id, type: "response", command: "shutdown", success: true }, () => {
      // refusal() proved there is no run, so the interactive mode exits now instead of deferring.
      try {
        context.shutdown();
      } catch {
        // A stale binding has no session left to close; the driver's budget ends the child.
      }
    });
  };

  const request = (line: string): void => {
    let parsed: unknown;
    try {
      parsed = JSON.parse(line);
    } catch {
      parsed = null;
    }
    if (typeof parsed !== "object" || parsed === null || !("type" in parsed) || typeof parsed.type !== "string") {
      send(channel, { type: "response", command: "parse", success: false, error: "parse_error" });
      return;
    }
    const type = parsed.type;
    const id = "id" in parsed ? parsed.id : undefined;
    const context = ctx;
    if (context === null) return; // Not bound yet: nothing is answered before session_start.
    try {
      if (type === "prompt") {
        prompt(id, "message" in parsed ? parsed.message : undefined, context);
      } else if (type === "shutdown") {
        shutdown(id, context);
      } else if (type === "get_state") {
        respond(id, type, state(context));
      } else if (type === "abort") {
        abort(id, context);
      } else {
        respond(id, type, undefined, "unknown_command");
      }
    } catch {
      respond(id, type, undefined, "internal_error");
    }
  };

  // A regular pane keeps the native keyboard. CCB submits directly to Pi so
  // a dispatch never sends Enter over text that arrived in the editor.
  const paneRequest = (socket: Socket, line: string): void => {
    const result = (reply: Record<string, unknown>, done?: () => void): void => {
      socket.end(JSON.stringify({ ...reply, pid: process.pid, instance: channel.instance }) + "\n", done);
    };
    const context = ctx;
    try {
      const value = JSON.parse(line);
      if (context === null || !context.hasUI || value.actor !== process.env.CCB_CALLER_ACTOR
          || value.launch !== process.env.CCB_SESSION_ID) {
        return result({ state: "blocked", reason: "pane_conflict" });
      }
      const current: Record<string, unknown> = { ...state(context), leafId: context.sessionManager.getLeafId() };
      const busy = paneExiting ? "sleep_in_progress" : refusal(context, "shutdown");
      if (value.operation === "interactive_probe") {
        return result({ state: busy ? "blocked" : "idle", reason: busy, ...current });
      }
      if (value.instance !== channel.instance
          || value.sessionId !== current.sessionId || value.sessionFile !== current.sessionFile
          || value.leafId !== current.leafId) {
        return result({ state: "blocked", reason: "session_conflict" });
      }
      if (value.operation === "interactive_install_draft") {
        if (busy && busy !== "draft_pending") return result({ state: "blocked", reason: busy });
        if (typeof value.draft !== "string" || context.ui.getEditorText() !== installedDraft) {
          return result({ state: "blocked", reason: "draft_pending" });
        }
        // A second transfer may include more keys received during the first.
        // It may replace only the text this transfer installed.
        if (value.draft !== installedDraft) {
          context.ui.setEditorText(value.draft);
          installedDraft = value.draft;
          channel.activity += 1;
        }
        return result({ state: "draft_installed" });
      }
      if (value.activity !== current.activity) {
        return result({ state: "blocked", reason: "activity_changed" });
      }
      if (busy) return result({ state: "blocked", reason: busy });
      if (value.operation === "interactive_submit") {
        if (typeof value.prompt !== "string" || !value.prompt.trim() || !context.model
            || !context.modelRegistry.hasConfiguredAuth(context.model)) {
          return result({ state: "blocked", reason: "prompt_unavailable" });
        }
        channel.activity += 1;
        try {
          pi.sendUserMessage(value.prompt);
        } catch {
          return result({ state: "unknown" });
        }
        return result({ state: "accepted" });
      }
      if (value.operation !== "interactive_exit") {
        return result({ state: "blocked", reason: "unknown_operation" });
      }
      paneExiting = true;
      exiting = "shutdown";
      result({ state: "exiting" }, () => {
        try {
          context.shutdown();
        } catch {
          paneExiting = false;
        }
      });
    } catch {
      result({ state: "blocked", reason: "native_unknown" });
    }
  };

  // -- session ---------------------------------------------------------------

  pi.on("session_start", (event: { reason?: unknown }, context: Ctx) => {
    const file = context.sessionManager.getSessionFile() ?? "";
    const id = context.sessionManager.getSessionId();
    if (!channel.panePath && channel.sessionFile !== "" && file !== channel.sessionFile) {
      // An in-process child session loads this extension too; the channel belongs to the session ccb started.
      if (event.reason !== "startup") send(channel, { type: "session_changed", sessionId: id, sessionFile: file });
      return;
    }
    channel.sessionFile = file;
    sessionId = id;
    sessionFile = file;
    ctx = context;
    channel.owner = request;
    if (channel.panePath) {
      if (event.reason === "startup" && process.env.CCB_PI_EMPTY_JOURNAL === "1") {
        persistEmptyJournal(context.sessionManager, process.env.PI_CODING_AGENT_SESSION_DIR);
      }
      channel.paneOwner = paneRequest;
      openPaneServer(channel);
    }
    if (context.hasUI) {
      // A widget factory is the supported way to be handed the TUI. This widget renders nothing.
      context.ui.setWidget("ccb-native", (tuiRef: Tui) => {
        tui = tuiRef;
        return { render: () => [], invalidate() {} };
      }, { placement: "belowEditor" });
      context.ui.onTerminalInput((data: string) => {
        channel.activity += 1;
        if (paneExiting) return { consume: true };
        // Use the same key matcher as the native editor, including remapped
        // submit and follow-up. Don't consume a dialog's confirmation key.
        if (mailbox && editor?.focused) {
          const kb = getKeybindings();
          if (matchesKey(data, "enter") || matchesKey(data, "alt+enter") ||
              kb.matches(data, "tui.input.submit") || kb.matches(data, "app.message.followUp") ||
              kb.matches(data, "tui.input.newLine") || data === "\x1b\r" || data === "\n" || data === "\x1b[13;2~") {
            return { consume: true };
          }
        }
        return undefined;
      });
    }
    const queued = channel.queued;
    channel.queued = [];
    for (const line of queued) request(line);
  });

  pi.on("session_shutdown", (event: { reason?: unknown }) => {
    if (ctx === null || channel.owner !== request) return;
    channel.owner = null; // A reload requeues requests until the new runtime binds.
    channel.paneOwner = null;
    if (event.reason === "quit") channel.paneServer?.close();
    ctx = null;
    // Whatever was in flight belongs to the new runtime now; nothing more is relayed from here.
    endRetry();
    clearTimeout(acceptTimer);
    acceptTimer = undefined;
    held = null;
    mailbox = null;
    clearTimeout(compactionTimer);
    if (event.reason === "quit") send(channel, { type: "exiting", reason: exiting, sessionId, sessionFile });
  });

  const refuse = (what: string, context: Ctx): { cancel: boolean } | undefined => {
    if (ctx === null || channel.panePath) return undefined;
    try {
      if (context.hasUI) context.ui.notify(`ccb keeps this Pi session: ${what} is disabled here.`, "warning");
    } catch {
      // The notice is advisory; the cancel is what protects the session.
    }
    return { cancel: true };
  };
  pi.on("session_before_switch", (event: { reason?: unknown }, context: Ctx) =>
    refuse(event.reason === "new" ? "/new" : "/resume and /import", context));
  pi.on("session_before_fork", (_event: never, context: Ctx) => refuse("/fork and /clone", context));
  pi.on("session_before_tree", (_event: never, context: Ctx) => refuse("/tree", context));

  // -- activity --------------------------------------------------------------

  pi.on("input", (event: { source?: unknown }) => {
    // Fail closed on submissions from another source, even if its text is
    // identical. Never write into the editor or alter a user's input.
    if (!live() || !mailbox) return;
    if (event.source !== "extension" || dispatch.getStore() !== mailbox.token) return { action: "handled" };
  });

  pi.on("user_bash", () => {
    if (live()) bashShells = process.getActiveResourcesInfo().filter((kind) => kind === "ProcessWrap").length;
  });

  pi.on("before_agent_start", () => {
    if (live()) starting = dispatch.getStore() ?? "local";
  });

  pi.on("agent_start", (_event: never, context: Ctx) => {
    if (!live()) return;
    const task = mailbox;
    // Pi retries via continue(), without another before_agent_start. Only
    // inherit ownership while holding this same task's failed run.
    const mine = task !== null && (task.accepted ? held !== null && starting === undefined : task.token === starting);
    starting = undefined;
    runOrigin = mine ? "mailbox" : "local";
    clearTimeout(retryTimer);
    retryTimer = undefined;
    if (mine) held = null;
    setCompacting(false);
    send(channel, { type: "agent_start", origin: runOrigin });
    if (!mine) return;
    if (!task.accepted) {
      task.accepted = true;
      clearTimeout(acceptTimer);
      acceptTimer = undefined;
      respond(task.id, "prompt");
    }
    if (task.abortIds.length) context.abort();
  });

  pi.on("agent_end", (event: { messages?: unknown }) => {
    if (!live()) return;
    channel.activity += 1;
    if (retrying) endRetry(); // The retried run is over, however it ended.
    const task = mailbox;
    const mine = runOrigin === "mailbox" && task?.accepted;
    const messages = mine && Array.isArray(event.messages) ? event.messages : [];
    const failed = failedRun(event.messages);
    if (failed) startRetry();
    if (mine) {
      // Pi retries, or compacts and retries, only after a run that failed: that agent_end is held
      // until no run follows it. Any other one is the task's last.
      if (failed) {
        held = messages;
        return;
      }
      finish(messages);
      return;
    }
    send(channel, { type: "agent_end", origin: "local", messages: [] });
  });

  pi.on("tool_execution_start", (event: { toolCallId?: unknown; toolName?: unknown }) => {
    if (!live()) return;
    send(channel, {
      type: "tool_execution_start",
      origin: runOrigin,
      toolCallId: String(event.toolCallId),
      toolName: String(event.toolName),
    });
  });

  pi.on("tool_execution_end", (event: { toolCallId?: unknown; toolName?: unknown; isError?: unknown }) => {
    if (!live()) return;
    send(channel, {
      type: "tool_execution_end",
      origin: runOrigin,
      toolCallId: String(event.toolCallId),
      toolName: String(event.toolName),
      isError: event.isError === true,
    });
  });

  // -- compaction ------------------------------------------------------------

  pi.on("session_before_compact", (event: { signal?: AbortSignal }) => {
    if (!live()) return;
    setCompacting(true);
    event.signal?.addEventListener("abort", () => setCompacting(false), { once: true });
  });

  pi.on("session_compact", () => {
    if (live()) setCompacting(false);
  });
}
