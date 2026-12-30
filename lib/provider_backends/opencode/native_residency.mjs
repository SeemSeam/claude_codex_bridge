// Use the native Prompt component in its existing slots. Keep drafts in the
// editor and return only readiness and identity to CCB.
import { randomUUID } from "node:crypto";
import { createServer } from "node:net";

const MAX_REQUEST = 8 * 1024 * 1024;
const INPUT_QUIET_MS = 1000;

export default {
  id: "ccb.native-residency",
  async tui(api, options) {
    if (!options?.socket || !options.actor || !options.launch) return;
    const instance = randomUUID();
    let activePrompt;
    let dispatching = false;
    let closing = false;
    let activity = 0;
    let lastInput = -Infinity;
    const noteInput = () => {
      activity += 1;
      lastInput = performance.now();
    };
    api.renderer.keyInput.on("keypress", noteInput);
    api.renderer.keyInput.on("paste", noteInput);
    api.lifecycle.onDispose(() => {
      api.renderer.keyInput.off("keypress", noteInput);
      api.renderer.keyInput.off("paste", noteInput);
    });

    function prompt(props, sessionID) {
      const binding = {
        composer: undefined,
        installedDraft: "",
        get sessionID() { return sessionID?.(); },
        get disabled() { return Boolean(props.disabled) || props.visible === false; },
      };
      return api.ui.Prompt({
        get sessionID() { return binding.sessionID; },
        get visible() { return props.visible; },
        get disabled() { return binding.disabled; },
        get onSubmit() { return props.on_submit; },
        ref(value) {
          binding.composer = value;
          if (value) activePrompt = binding;
          else if (activePrompt === binding) activePrompt = undefined;
          props.ref?.(value);
        },
        get right() {
          return sessionID
            ? api.ui.Slot({ name: "session_prompt_right", session_id: binding.sessionID })
            : api.ui.Slot({ name: "home_prompt_right" });
        },
      });
    }

    api.slots.register({
      slots: {
        home_prompt(_ctx, props) { return prompt(props); },
        session_prompt(_ctx, props) { return prompt(props, () => props.session_id); },
      },
    });
    const unsubscribe = api.event.on("session.status", (event) => {
      if (event.properties.sessionID === activePrompt?.sessionID) {
        activity += 1;
        if (event.properties.status.type !== "idle") dispatching = false;
      }
    });
    api.lifecycle.onDispose(unsubscribe);

    function observation() {
      const binding = activePrompt;
      const sessionId = binding?.sessionID ?? null;
      const composer = binding?.composer;
      const freshHome = !sessionId && api.route.current.name === "home";
      let reason = "";
      if (!api.state.ready || !composer?.current || (!freshHome && !api.state.session.get(sessionId))) {
        reason = "editor_unavailable";
      } else if (closing || dispatching
          || (sessionId && ![undefined, "idle"].includes(api.state.session.status(sessionId)?.type))) {
        reason = "native_busy";
      } else if (binding.disabled || api.ui.dialog.open || !composer.focused
          || (sessionId && (api.state.session.permission(sessionId).length || api.state.session.question(sessionId).length))) {
        reason = "dialog";
      } else if (composer.current.mode === "shell" || composer.current.input.length || composer.current.parts.length) {
        reason = "editor_draft";
      } else if (performance.now() - lastInput < INPUT_QUIET_MS) {
        reason = "input_active";
      }
      return { pid: process.pid, instance, sessionId, freshHome, activity, state: reason ? "blocked" : "idle", reason };
    }

    function answer(socket, line) {
      const reply = (message) => socket.end(JSON.stringify(message) + "\n");
      let request;
      try {
        request = JSON.parse(line);
      } catch {
        return socket.end();
      }
      if (request?.actor !== options.actor || request.launch !== options.launch) return socket.end();
      const state = observation();
      if (request.operation === "interactive_probe") return reply(state);
      if (request.sessionId !== state.sessionId || request.instance !== instance) {
        return reply({ ...state, state: "blocked", reason: "session_changed" });
      }
      if (request.operation === "interactive_install_draft" && state.sessionId) {
        if (state.reason && state.reason !== "editor_draft") return reply(state);
        const binding = activePrompt;
        const current = binding.composer.current;
        if (typeof request.draft !== "string" || current.mode === "shell" ||
            current.parts.length || current.input !== binding.installedDraft) {
          return reply({ ...state, state: "blocked", reason: "editor_draft" });
        }
        if (request.draft !== binding.installedDraft) {
          binding.composer.set({ input: request.draft, parts: [] });
          binding.installedDraft = request.draft;
          activity += 1;
        }
        return reply({ ...state, state: "draft_installed" });
      }
      if (request.activity !== activity) return reply({ ...state, state: "blocked", reason: "session_changed" });
      if (state.reason) return reply(state);

      if (request.operation === "interactive_exit" && state.sessionId) {
        closing = true;
        reply({ ...state, state: "exiting" });
        api.keymap.dispatchCommand("app.exit");
      } else if (request.operation === "interactive_submit" && typeof request.prompt === "string" && request.prompt.trim()) {
        dispatching = true;
        activity += 1;
        activePrompt.composer.set({ input: request.prompt, parts: [] });
        activePrompt.composer.submit();
        reply({ ...state, state: "submitted" });
      } else {
        reply({ ...state, state: "blocked", reason: "request_invalid" });
      }
    }

    const server = createServer((socket) => {
      let buffer = "";
      let received = 0;
      socket.setEncoding("utf8");
      socket.setTimeout(2000, () => socket.destroy());
      socket.on("error", () => socket.destroy());
      socket.on("data", (data) => {
        received += Buffer.byteLength(data);
        if (received > MAX_REQUEST) return socket.destroy();
        const end = data.indexOf("\n");
        if (end < 0) {
          buffer += data;
          return;
        }
        socket.pause();
        try {
          answer(socket, buffer + data.slice(0, end));
        } catch {
          // A request interrupted inside the native API has no safe retry.
          socket.destroy();
        }
      });
    });
    server.on("error", () => server.close());
    server.listen(options.socket, () => server.unref());
    api.lifecycle.onDispose(() => server.close());
  },
};
