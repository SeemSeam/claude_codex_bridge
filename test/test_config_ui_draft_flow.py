"""Behavioral checks for the config panel draft, render and review guards.

The inline page script runs in Node against a DOM stub that parses the real page markup into
a node tree; every scenario drives real handlers — static ids, delegated listeners and
rendered canvas panes alike — and inspects the requests the page sends to the config service.
"""
from __future__ import annotations

import json
import shutil
import subprocess

import pytest

from cli.services.config_ui import config_ui_asset_path

_DIGEST = "a" * 64
_SAVED_DIGEST = "b" * 64
_EXTERNAL_DIGEST = "c" * 64
_CONFIG_TEXT = 'version = 2\nentry_window = "main"\n\n[windows]\nmain = "coder:codex"\n'
_RENDERED_TEXT = _CONFIG_TEXT + '\n[agents.coder]\nrole = "agentroles.coder"\n'
_LATEST_TEXT = _RENDERED_TEXT + 'model = "gpt-x"\n'
_EDIT = 'mutateVisual(() => setOverlayField("coder", "role", "agentroles.coder"))'
_SESSION = {
    'schema_version': 2,
    'mode': 'editor',
    'project_root': '/demo',
    'config_path': '/demo/.ccb/ccb.config',
    'config_exists': True,
    'runtime_summary': {'os_platform': 'linux', 'effective_mux_backend': None},
}


def _editor(agents: dict[str, object] | None = None) -> dict[str, object]:
    document: dict[str, object] = {'version': 2, 'entry_window': 'main', 'windows': {'main': 'coder:codex'}}
    if agents:
        document['agents'] = agents
    return {
        'schema_version': 1,
        'source_shape': 'windows',
        'comments_present': False,
        'visual_supported': True,
        'unsupported_reason': None,
        'document': document,
        'entry_window': 'main',
        'windows': [{
            'name': 'main', 'layout': 'coder:codex',
            'tree': {'kind': 'leaf', 'name': 'coder', 'provider': 'codex', 'workspace_mode': 'inplace', 'percent': None},
        }],
        'rich_available': False,
        'residency': {'agents': []},
    }


def _validation(agents: dict[str, object] | None = None) -> dict[str, object]:
    return {
        'status': 'valid', 'version': 2, 'agent_names': ['coder'], 'restart_bound_agents': [],
        'default_agents': [], 'warnings': [], 'editor': _editor(agents),
    }


def _config(text: str = _CONFIG_TEXT, digest: str = _DIGEST) -> dict[str, object]:
    return {
        'schema_version': 1, 'exists': True, 'path': '/demo/.ccb/ccb.config', 'text': text,
        'digest': digest, 'editor': _editor(), 'profiles': [], 'memory_scope': 'current',
    }


def _preview(digest: str = _DIGEST) -> dict[str, object]:
    return {
        'status': 'previewed', 'changed': True,
        'diff': '--- .ccb/ccb.config (active)\n+++ .ccb/ccb.config (candidate)\n@@\n+role\n',
        'validation': _validation({'coder': {'role': 'agentroles.coder'}}), 'digest': digest,
    }


_RUNNER_JS = r"""
const fs = require("fs");
const vm = require("vm");

const html = fs.readFileSync(process.argv[1], "utf8");
const scenario = JSON.parse(process.argv[2]);
const scriptSource = html.match(/<script>([\s\S]*?)<\/script>/)[1];

// The page markup is parsed once into a real node tree: handlers bound to static ids,
// delegated listeners and rendered canvas markup all fire, so tests drive the page the way
// a browser would instead of stand-ins.

const elements = new Map();

const VOID_TAGS = new Set(["area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"]);
const ENTITIES = { quot: '"', amp: "&", lt: "<", gt: ">", apos: "'", nbsp: "\u00a0" };
function decodeEntities(value) {
  return String(value).replace(/&([a-zA-Z]+|#[0-9]+);/g, (whole, name) => {
    if (Object.prototype.hasOwnProperty.call(ENTITIES, name)) return ENTITIES[name];
    if (name.charAt(0) === "#") {
      const code = Number(name.slice(1));
      if (Number.isFinite(code)) {
        try { return String.fromCodePoint(code); } catch (_error) { return whole; }
      }
    }
    return whole;
  });
}

function parseAttributes(source) {
  const attrs = Object.create(null);
  const attrRe = /([a-zA-Z_:@][-\w:.]*)(?:\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s"'=<>`]+)))?/g;
  let match;
  while ((match = attrRe.exec(source)) !== null) {
    const raw = match[2] !== undefined ? match[2] : match[3] !== undefined ? match[3] : match[4];
    attrs[match[1].toLowerCase()] = raw === undefined ? "" : decodeEntities(raw);
  }
  return attrs;
}

function registerTreeIds(node) {
  if (!node || typeof node !== "object") return;
  if (node.id) elements.set(node.id, node);
  (node.children || []).forEach(registerTreeIds);
}

function evictTreeIds(node) {
  if (!node || typeof node !== "object") return;
  if (node.id && elements.get(node.id) === node) elements.delete(node.id);
  (node.children || []).forEach(evictTreeIds);
}

function parseSimpleToken(raw) {
  const token = { tag: null, id: null, classes: [], attrs: [] };
  const tokenRe = /([a-zA-Z][-\w]*|\*)|\.([-\w]+)|#([-\w]+)|\[([-\w]+)(?:="([^"]*)")?\]/g;
  let match;
  while ((match = tokenRe.exec(raw)) !== null) {
    if (match[1] !== undefined) token.tag = match[1] === "*" ? null : match[1].toUpperCase();
    else if (match[2] !== undefined) token.classes.push(match[2]);
    else if (match[3] !== undefined) token.id = match[3];
    else token.attrs.push({ name: match[4].toLowerCase(), value: match[5] });
  }
  return token;
}

function parseSelector(selector) {
  return String(selector).split(",").map((group) => group.trim().replace(/\s*>\s*/g, " > ").split(/\s+/).filter(Boolean).map((part) => part === ">" ? part : parseSimpleToken(part)));
}

function matchToken(node, token) {
  if (!node || typeof node.tagName !== "string") return false;
  if (token.tag && node.tagName !== token.tag) return false;
  if (token.id && node.id !== token.id) return false;
  if (token.classes.some((name) => !node.classList.contains(name))) return false;
  for (const attr of token.attrs) {
    const value = node.getAttribute(attr.name);
    if (value === null) return false;
    if (attr.value !== undefined && value !== attr.value) return false;
  }
  return true;
}

function matchGroup(node, group) {
  if (!matchToken(node, group[group.length - 1])) return false;
  let cursor = node.parent;
  for (let index = group.length - 2; index >= 0; index -= 1) {
    if (group[index] === ">") {
      if (!matchToken(cursor, group[--index])) return false;
      cursor = cursor.parent;
      continue;
    }
    while (cursor && !matchToken(cursor, group[index])) cursor = cursor.parent;
    if (!cursor) return false;
    cursor = cursor.parent;
  }
  return true;
}

function selectFrom(root, selector, collectAll) {
  const groups = parseSelector(selector);
  const found = [];
  const visit = (node) => {
    (node.children || []).forEach((child) => {
      if (groups.some((group) => matchGroup(child, group))) found.push(child);
      visit(child);
    });
  };
  visit(root);
  return collectAll ? found : (found[0] || null);
}

function parseMarkup(source, parent) {
  const stack = [parent];
  const tagRe = /<!--[\s\S]*?-->|<![^>]*>|<\/([a-zA-Z][-\w:]*)[^>]*>|<([a-zA-Z][-\w:]*)((?:"[^"]*"|'[^']*'|[^>"'])*)(\/?)>/g;
  let match;
  // Static markup copy is kept per element so the harness can assert on visible dialog text.
  let scanned = 0;
  const addStaticText = (raw) => {
    const text = decodeEntities(raw.replace(/<!--[\s\S]*?-->/g, " ")).replace(/\s+/g, " ").trim();
    if (!text) return;
    const host = stack[stack.length - 1];
    host.staticText = `${host.staticText} ${text}`.trim();
  };
  while ((match = tagRe.exec(source)) !== null) {
    addStaticText(source.slice(scanned, match.index));
    scanned = tagRe.lastIndex;
    if (match[1] !== undefined) {
      const name = match[1].toLowerCase();
      for (let index = stack.length - 1; index > 0; index -= 1) {
        if (stack[index].tagName.toLowerCase() === name) { stack.length = index; break; }
      }
      continue;
    }
    if (match[2] === undefined) continue;
    const name = match[2].toLowerCase();
    const element = createNode(name, parseAttributes(match[3] || ""));
    element.parent = stack[stack.length - 1];
    stack[stack.length - 1].children.push(element);
    registerTreeIds(element);
    if (name === "script" || name === "style") {
      const rest = source.slice(tagRe.lastIndex);
      const closing = rest.match(new RegExp(`</${name}\\s*>`, "i"));
      tagRe.lastIndex += closing ? closing.index + closing[0].length : rest.length;
      scanned = tagRe.lastIndex;
      continue;
    }
    if (!VOID_TAGS.has(name) && match[4] !== "/") stack.push(element);
  }
}

function makeClassList(initial = []) {
  const set = new Set(initial);
  return {
    add(...names) { names.forEach((n) => set.add(n)); },
    remove(...names) { names.forEach((n) => set.delete(n)); },
    toggle(name, force) {
      if (force === undefined) {
        if (set.has(name)) { set.delete(name); return false; }
        set.add(name); return true;
      }
      if (force) set.add(name); else set.delete(name);
      return Boolean(force);
    },
    contains(name) { return set.has(name); }
  };
}

function createNode(tag, attrs = Object.create(null)) {
  const listeners = Object.create(null);
  const children = [];
  const classList = makeClassList(String(attrs.class || "").split(/\s+/).filter(Boolean));
  const node = {
    tagName: String(tag).toUpperCase(),
    id: attrs.id || "",
    parent: null,
    hidden: attrs.hidden !== undefined,
    disabled: attrs.disabled !== undefined,
    checked: attrs.checked !== undefined,
    indeterminate: false,
    readOnly: attrs.readonly !== undefined,
    open: attrs.open !== undefined,
    value: attrs.value !== undefined ? attrs.value : "",
    textContent: "",
    staticText: "",
    className: String(attrs.class || ""),
    src: attrs.src || "",
    rel: attrs.rel || "",
    dataset: Object.create(null),
    style: Object.create(null),
    classList,
    options: children,
    children,
    setAttribute(name, value) { attrs[String(name).toLowerCase()] = String(value); },
    getAttribute(name) {
      const key = String(name).toLowerCase();
      return Object.prototype.hasOwnProperty.call(attrs, key) ? attrs[key] : null;
    },
    removeAttribute(name) { delete attrs[String(name).toLowerCase()]; },
    append(...nodes) {
      for (const child of nodes) {
        if (child && typeof child === "object") { child.parent = node; registerTreeIds(child); }
        children.push(child);
      }
    },
    replaceChildren(...nodes) {
      children.forEach(evictTreeIds);
      children.length = 0;
      node.staticText = "";
      for (const child of nodes) {
        if (child && typeof child === "object") { child.parent = node; registerTreeIds(child); }
        children.push(child);
      }
    },
    remove() {
      const host = node.parent;
      if (!host) return;
      evictTreeIds(node);
      const index = host.children.indexOf(node);
      if (index !== -1) host.children.splice(index, 1);
      node.parent = null;
    },
    contains(other) {
      for (let cursor = other; cursor; cursor = cursor.parent) {
        if (cursor === node) return true;
      }
      return false;
    },
    closest(selector) {
      const groups = parseSelector(selector);
      for (let cursor = node; cursor; cursor = cursor.parent) {
        if (groups.some((group) => matchGroup(cursor, group))) return cursor;
      }
      return null;
    },
    querySelector(selector) { return selectFrom(node, selector, false); },
    querySelectorAll(selector) { return selectFrom(node, selector, true); },
    addEventListener(type, fn) {
      if (!listeners[type]) listeners[type] = [];
      listeners[type].push(fn);
    },
    async dispatch(type, event = {}) {
      for (let current = node; current; current = current.parent) {
        for (const fn of current.listeners[type] || []) {
          await fn({ target: node, currentTarget: current, ...event });
        }
      }
    },
    focus() { documentObj.activeElement = node; },
    blur() { if (documentObj.activeElement === node) documentObj.activeElement = null; },
    scrollIntoView() {},
    getBoundingClientRect() { return { left: 0, top: 0, right: 0, bottom: 0, width: 0, height: 0 }; },
    showModal() { node.open = true; },
    close() { node.open = false; },
    get innerHTML() { return htmlSource; },
    set innerHTML(value) {
      children.forEach(evictTreeIds);
      children.length = 0;
      node.staticText = "";
      htmlSource = String(value);
      parseMarkup(htmlSource, node);
    }
  };
  node.listeners = listeners;
  let htmlSource = "";
  for (const name of Object.keys(attrs)) {
    if (name.indexOf("data-") === 0) {
      node.dataset[name.slice(5).replace(/-([a-z])/g, (_, c) => c.toUpperCase())] = attrs[name];
    }
  }
  return node;
}

function getEl(id) {
  if (!elements.has(id)) elements.set(id, createNode("div", { id }));
  return elements.get(id);
}

function describeFocus(node) {
  const data = node.dataset || {};
  return {
    panePath: data.panePath !== undefined ? data.panePath : null,
    field: data.field || null,
    windowIndex: data.windowIndex !== undefined ? data.windowIndex : null,
    id: node.id || null
  };
}

const documentRoot = createNode("document");
parseMarkup(html, documentRoot);
const documentObj = {
  documentElement: documentRoot.querySelector("html") || documentRoot,
  head: documentRoot.querySelector("head") || documentRoot,
  body: documentRoot.querySelector("body") || documentRoot,
  title: "",
  activeElement: null,
  createElement(tag) { return createNode(tag); },
  getElementById(id) { return getEl(id); },
  querySelector(selector) { return selectFrom(documentRoot, selector, false); },
  querySelectorAll(selector) { return selectFrom(documentRoot, selector, true); },
  addEventListener() {}
};

const requests = [];
const posts = {};
let pendingFetches = 0;
let activeDeferred = 0;
const deferred = [];
let sandbox = null;
function toRealm(value) {
  return vm.runInContext("JSON.parse", sandbox)(JSON.stringify(value));
}
function response(payload, status = 200) {
  return { ok: status < 400, status, statusText: "Status", async json() { return toRealm(payload); } };
}
function defaults(pathname) {
  if (pathname === "/api/theme") return { theme: "system", available_themes: ["system", "dark", "light"] };
  if (pathname === "/api/capabilities") return { providers: [] };
  if (pathname === "/api/session") return scenario.session;
  if (pathname === "/api/storage/summary") return {total_bytes: 0, by_agent: {}};
  if (pathname === "/api/config") return scenario.config;
  if (pathname === "/api/render") return { status: "rendered", text: scenario.renderText, validation: {}, editor: scenario.renderEditor };
  return {};
}
function respond(pathname, options) {
  const queue = (scenario.respond || {})[pathname] || [];
  const spec = queue.length ? queue.shift() : null;
  if (spec && spec.defer) {
    activeDeferred += 1;
    return new Promise((resolve, reject) => {
      deferred.push({ release() { activeDeferred -= 1; resolve(response(spec.payload || {}, spec.status || 200)); } });
      if (options && options.signal) {
        options.signal.addEventListener("abort", () => reject(Object.assign(new Error("Aborted"), { name: "AbortError" })));
      }
    });
  }
  if (spec && spec.network) return Promise.reject(new TypeError("network failure"));
  if (spec) return Promise.resolve(response(spec.payload || {}, spec.status || 200));
  return Promise.resolve(response(defaults(pathname)));
}

const windowObj = {
  location: { href: "http://127.0.0.1:43123/?token=test-token", search: "?token=test-token", protocol: "http:" },
  history: { replaceState() {} },
  matchMedia() { return { matches: false, addEventListener() {}, addListener() {} }; },
  setTimeout: (fn, ms) => globalThis.setTimeout(fn, ms),
  clearTimeout: globalThis.clearTimeout,
  scrollTo() {},
  confirm() { return true; },
  prompt() { return null; },
  alert() {},
  document: documentObj,
  navigator: { languages: ["en-US"], language: "en-US" },
  localStorage: { getItem() { return null; }, setItem() {} },
  getComputedStyle() { return { getPropertyValue() { return ""; } }; },
  URL,
  URLSearchParams,
  AbortController,
  async fetch(url, options) {
    const pathname = new URL(String(url), windowObj.location.href).pathname;
    const body = (options && options.body) || "";
    requests.push(pathname);
    if (body) {
      try { posts[pathname] = JSON.parse(body); } catch (_error) { posts[pathname] = body; }
    }
    pendingFetches += 1;
    try {
      return await respond(pathname, options);
    } finally {
      pendingFetches -= 1;
    }
  }
};

sandbox = vm.createContext({
  window: windowObj,
  document: documentObj,
  navigator: windowObj.navigator,
  localStorage: windowObj.localStorage,
  getComputedStyle: windowObj.getComputedStyle,
  URL,
  URLSearchParams,
  AbortController,
  fetch: windowObj.fetch,
  setTimeout: windowObj.setTimeout,
  clearTimeout: globalThis.clearTimeout,
  console
});

const run = (code) => vm.runInContext(code, sandbox);
const sleep = (ms) => new Promise((resolve) => globalThis.setTimeout(resolve, ms));
async function flush(times = 1) {
  for (let index = 0; index < times; index += 1) {
    await new Promise((resolve) => globalThis.setImmediate(resolve));
  }
}
async function settle() {
  for (let attempt = 0; attempt < 600; attempt += 1) {
    await flush(1);
    if (pendingFetches <= activeDeferred) {
      await flush(4);
      return;
    }
  }
  throw new Error("requests did not settle");
}
function visibleText(node) {
  if (!node || node.hidden) return "";
  const own = (node.children || []).length ? "" : (node.textContent || "");
  return [node.staticText || "", own].concat((node.children || []).map(visibleText)).join(" ")
    .replace(/\s+/g, " ").trim();
}

function snapshot() {
  const badge = (id) => getEl(id).dataset.state;
  return {
    state: run("draftState()"),
    revision: run("draftRevision"),
    dirty: run("draftDirty"),
    detached: run("visualDetached"),
    renderPromise: run("visualRenderPromise") !== null,
    readOnly: getEl("tomlEditor").readOnly,
    editorValue: getEl("tomlEditor").value,
    draftText: run("draftText"),
    baselineDigest: run("baseline.digest"),
    reviewDisabled: getEl("reviewChangesBtn").disabled,
    splitDisabled: getEl("staticSplitLr").disabled,
    reviewOpen: getEl("configReview").open,
    reviewSummary: getEl("reviewChangesList").innerHTML,
    reviewSummaryHidden: getEl("reviewChangesList").hidden,
    reviewText: getEl("configReview").open ? visibleText(getEl("configReview")) : "",
    badges: { diff: badge("diffState"), validate: badge("validateState"), backup: badge("backupState") },
    refusal: getEl("applyRefusal").hidden ? "" : getEl("applyRefusal").textContent,
    recovery: getEl("reviewRecovery").children.map((node) => node.dataset.recovery),
    saveOnlyDisabled: getEl("saveActiveBtn").disabled,
    page: run("workspacePage"),
    pages: {
      layout: !getEl("config-editor-section").hidden,
      settings: !getEl("project-settings").hidden,
      storage: !getEl("agent-session-storage").hidden,
      options: !getEl("project-options").hidden,
      advanced: !getEl("advanced-section").hidden
    },
    workspace: documentObj.documentElement.dataset.workspace,
    menuOpen: getEl("preferencesMenu").open,
    draftActionsHidden: getEl("draftActions").hidden,
    actions: {
      retryHidden: getEl("retryLoadBtn").hidden,
      recheckHidden: getEl("recheckDraftBtn").hidden,
      discardHidden: getEl("discardDraftBtn").hidden,
      reviewHidden: getEl("reviewChangesBtn").hidden
    },
    notice: {
      hidden: getEl("actionNotice").hidden,
      text: getEl("actionDetail").textContent,
      warn: getEl("actionNotice").classList.contains("warn")
    },
    editor: {
      panes: getEl("staticLayoutPreview").querySelectorAll("[data-pane-path]").map((pane) => ({
        path: pane.dataset.panePath,
        pressed: pane.getAttribute("aria-pressed")
      })),
      inspector: getEl("staticInspector").innerHTML.replace(/<[^>]*>/g, " ").replace(/\s+/g, " ").trim(),
      focus: documentObj.activeElement ? describeFocus(documentObj.activeElement) : null
    },
    selection: { window: run("selectedWindowIndex"), pane: run("JSON.stringify(selectedPanePath)") },
    affordance: {
      discardDisabled: getEl("discardDraftBtn").disabled,
      profileDisabled: getEl("saveProfileBtn").disabled,
      badge: getEl("projectConfigState").textContent,
      badgeTone: getEl("projectConfigState").dataset.tone,
      badgeTitle: getEl("projectConfigState").title
    },
    residency: {
      editNoticeHidden: getEl("residencyEditNotice").hidden,
      editNotice: getEl("residencyEditNotice").textContent,
      tableHidden: getEl("residencyTableWrap").hidden,
      refreshDisabled: getEl("residencyRefreshBtn").disabled
    },
    posts: { ...posts },
    requests: [...requests]
  };
}

(async () => {
  vm.runInContext(scriptSource, sandbox);
  await sleep(20);
  await settle();
  const outputs = { initial: snapshot(), steps: [] };
  let oldPromise = null;
  for (const step of scenario.steps) {
    const extra = {};
    if (step.do === "edit") {
      run(step.code);
    } else if (step.do === "call") {
      // A render promise that never settles would spin awaitVisualRender() forever: skip and report.
      if (run("visualRenderPromise") !== null) extra.callSkipped = "render pending";
      else await run(step.code);
    } else if (step.do === "start") {
      // Starts an async handler without awaiting it, so a deferred response can be overtaken by later steps.
      run(step.code);
    } else if (step.do === "type" || step.do === "change") {
      const element = getEl(step.id);
      if (step.value !== undefined) element.value = step.value;
      if (step.checked !== undefined) element.checked = step.checked;
      await element.dispatch(step.do === "type" ? "input" : "change");
    } else if (step.do === "capture_promise") {
      oldPromise = run("visualRenderPromise");
    } else if (step.do === "old_settled") {
      extra.oldSettled = await Promise.race([
        oldPromise.then(() => true, () => true),
        new Promise((resolve) => globalThis.setImmediate(() => resolve(false)))
      ]);
    } else if (step.do === "release") {
      deferred.shift().release();
    } else if (step.do === "await_render") {
      await run("visualRenderPromise");
      extra.render = run("visualRenderPromise") === null ? await run("awaitVisualRender()") : "skipped";
    } else if (step.do === "click") {
      await getEl(step.id).dispatch("click");
    } else if (step.do === "click_window") {
      // Window tabs are rendered markup: the parsed tree lets the real rail handler see the click.
      const tab = getEl("staticWindowRail").querySelector(`[data-window-index="${step.index}"]`);
      if (!tab || !tab.parent) throw new Error(`no window tab for index ${step.index}`);
      documentObj.activeElement = tab;
      await tab.dispatch("click");
    } else if (step.do === "click_pane") {
      // A canvas pane click is the one way into an Agent editor: activate the pane, let the page react.
      const key = step.path === undefined ? "" : String(step.path);
      const pane = getEl("staticLayoutPreview").querySelector(`[data-pane-path="${key}"]`);
      if (!pane || !pane.parent) throw new Error(`no canvas pane with path "${key}"`);
      documentObj.activeElement = pane;
      await pane.dispatch("click");
    } else if (step.do === "click_back") {
      // The inspector's back control restores focus to the selected pane through the real handler.
      const back = (elements.has("inspectorBackBtn") ? elements.get("inspectorBackBtn") : null)
        || getEl("staticInspector").querySelector('[data-editor-back="layout"]');
      if (!back || !back.parent) throw new Error("no inspector back control in the rendered inspector");
      await back.dispatch("click");
    } else if (step.do === "click_residency_edit") {
      const button = getEl("residencyTableBody").querySelector(`[data-residency-edit="${step.agent}"]`);
      if (!button) throw new Error(`no residency edit button for ${step.agent}`);
      extra.residencyEditDisabled = button.disabled;
      await button.dispatch("click");
    } else {
      throw new Error(`unknown step ${step.do}`);
    }
    await sleep(step.wait === undefined ? 170 : step.wait);
    await settle();
    outputs.steps.push({ name: step.name, ...snapshot(), ...extra });
  }
  process.stdout.write(JSON.stringify(outputs));
})().catch((err) => {
  process.stderr.write(String(err && err.stack ? err.stack : err) + "\n");
  process.exit(1);
});
"""


def _run(steps: list[dict[str, object]], respond: dict[str, list[dict[str, object]]] | None = None,
         config: dict[str, object] | None = None, render_text: str = _RENDERED_TEXT,
         render_editor: dict[str, object] | None = None) -> dict[str, object]:
    if not shutil.which("node"):
        pytest.skip("requires Node.js")
    scenario = {
        "steps": steps,
        "respond": respond or {},
        "session": _SESSION,
        "config": config or _config(),
        "renderText": render_text,
        "renderEditor": render_editor or _editor({'coder': {'role': 'agentroles.coder'}}),
    }
    result = subprocess.run(
        ["node", "-e", _RUNNER_JS, str(config_ui_asset_path()), json.dumps(scenario)],
        capture_output=True, text=True, check=False, timeout=90,
    )
    assert result.returncode == 0, f"node runner failed:\nstdout={result.stdout}\nstderr={result.stderr}"
    return json.loads(result.stdout)


def _steps(result: dict[str, object]) -> dict[str, dict[str, object]]:
    return {step["name"]: step for step in result["steps"]}  # type: ignore[return-value]


def test_draft_flow_render_settles_and_unlocks_editing_and_review() -> None:
    result = _run(
        [
            {"do": "edit", "name": "edit", "code": _EDIT, "wait": 0},
            {"do": "await_render", "name": "rendered"},
            {"do": "call", "name": "review", "code": "openReview()"},
        ],
        {"/api/preview": [{"payload": _preview()}]},
    )
    initial = result["initial"]
    steps = _steps(result)

    assert initial["state"] == "clean" and initial["reviewDisabled"] is True and initial["readOnly"] is False
    editing = steps["edit"]
    assert editing["renderPromise"] is True and editing["readOnly"] is True and editing["reviewDisabled"] is True

    rendered = steps["rendered"]
    # The settled render must release the pending promise, the textarea and every consumer.
    assert rendered["renderPromise"] is False and rendered["readOnly"] is False
    assert rendered["render"] == {"error": None}
    assert rendered["state"] == "dirty" and rendered["draftText"] == _RENDERED_TEXT
    assert rendered["editorValue"] == _RENDERED_TEXT and rendered["baselineDigest"] == _DIGEST
    assert rendered["reviewDisabled"] is False and rendered["splitDisabled"] is False

    review = steps["review"]
    assert "callSkipped" not in review and review["reviewOpen"] is True
    assert review["badges"] == {"diff": "ready", "validate": "passed", "backup": "waiting"}
    assert review["saveOnlyDisabled"] is False
    assert review["posts"]["/api/preview"]["expected_digest"] == _DIGEST
    assert review["posts"]["/api/preview"]["text"] == _RENDERED_TEXT


def test_draft_flow_superseded_render_settles_at_once_and_latest_text_wins() -> None:
    stale = {"defer": True, "payload": {"status": "rendered", "text": _RENDERED_TEXT, "editor": _editor()}}
    result = _run(
        [
            {"do": "edit", "name": "first_edit", "code": _EDIT},
            {"do": "capture_promise", "name": "captured"},
            {"do": "edit", "name": "second_edit", "wait": 0,
             "code": 'mutateVisual(() => setOverlayField("coder", "model", "gpt-x"))'},
            {"do": "old_settled", "name": "old_settled", "wait": 0},
            {"do": "release", "name": "released"},
        ],
        {"/api/render": [stale]},
        render_text=_LATEST_TEXT,
        render_editor=_editor({'coder': {'role': 'agentroles.coder', 'model': 'gpt-x'}}),
    )
    steps = _steps(result)
    assert steps["first_edit"]["renderPromise"] is True and steps["captured"]["renderPromise"] is True
    # A superseded debounce is settled by its replacement instead of leaving consumers waiting.
    assert steps["old_settled"]["oldSettled"] is True
    released = steps["released"]
    assert released["draftText"] == _LATEST_TEXT and released["editorValue"] == _LATEST_TEXT
    assert released["renderPromise"] is False and released["readOnly"] is False
    assert released["state"] == "dirty" and released["reviewDisabled"] is False


def test_draft_flow_save_only_write_reports_backup_and_manual_restart_notice() -> None:
    saved = {
        "status": "saved", "saved": True, "changed": True, "restart_required": True,
        "digest": _SAVED_DIGEST, "backup_path": "/demo/.ccb/ccb.config.bak.1",
        "validation": _validation({'coder': {'role': 'agentroles.coder'}}),
        "residency_changed_agents": [],
    }
    result = _run(
        [
            {"do": "edit", "name": "edit", "code": _EDIT},
            {"do": "await_render", "name": "rendered"},
            {"do": "call", "name": "review", "code": "openReview()"},
            {"do": "call", "name": "applied", "code": "saveDraft()"},
        ],
        {"/api/preview": [{"payload": _preview()}], "/api/apply": [{"payload": saved}]},
    )
    steps = _steps(result)
    assert "callSkipped" not in steps["review"] and "callSkipped" not in steps["applied"]
    # Save-only means the exact reviewed text and digest — no mode, and no runtime/reload call.
    assert steps["applied"]["posts"]["/api/apply"] == {"text": _RENDERED_TEXT, "expected_digest": _DIGEST}
    assert "/api/reload" not in steps["applied"]["requests"]
    applied = steps["applied"]
    # A confirmed write advances the baseline to the saved digest and clears the draft.
    assert applied["state"] == "clean" and applied["dirty"] is False
    assert applied["baselineDigest"] == _SAVED_DIGEST and applied["draftText"] == _RENDERED_TEXT
    # The timestamped backup stays on record; the runtime badges die with the reload flow.
    assert applied["badges"]["backup"] == "passed" and set(applied["badges"]) == {"diff", "validate", "backup"}
    # The confirmed changed-save result names the manual stop/start step; the pre-write summary is gone.
    assert applied["reviewOpen"] is True and applied["reviewSummaryHidden"] is True
    assert "restart" in applied["reviewText"].lower()


def test_draft_flow_conflict_and_unknown_outcome_preserve_the_draft() -> None:
    conflict = {"status": 409, "payload": {"status": "conflict", "error": "changed outside", "current_digest": _EXTERNAL_DIGEST}}
    result = _run(
        [
            {"do": "edit", "name": "edit", "code": _EDIT},
            {"do": "await_render", "name": "rendered"},
            {"do": "call", "name": "conflict", "code": "openReview()"},
            {"do": "call", "name": "compared", "code": "reloadCurrentAndCompare()"},
            {"do": "call", "name": "applied", "code": "saveDraft()"},
            {"do": "call", "name": "reconciled", "code": "reconcileSaved()"},
        ],
        {
            "/api/config": [{"payload": _config()}, {"payload": _config(_CONFIG_TEXT + "# external\n", _EXTERNAL_DIGEST)},
                            {"payload": _config(_CONFIG_TEXT + "# external\n", _EXTERNAL_DIGEST)}],
            "/api/preview": [conflict, {"payload": _preview(_EXTERNAL_DIGEST)}],
            "/api/apply": [{"network": True}],
        },
    )
    steps = _steps(result)
    conflicted = steps["conflict"]
    assert conflicted["state"] == "conflict" and conflicted["baselineDigest"] == _DIGEST
    assert conflicted["saveOnlyDisabled"] is True
    assert "outside this editor" in conflicted["refusal"] and conflicted["recovery"] == ["reload"]
    # Nothing was written, so the confirmed-save restart notice must not show here.
    assert "restart" not in conflicted["reviewText"].lower()

    compared = steps["compared"]
    # The draft survives; only an explicit re-read compares it against the file as it is now.
    assert compared["state"] == "dirty" and compared["draftText"] == _RENDERED_TEXT
    assert compared["baselineDigest"] == _EXTERNAL_DIGEST
    assert compared["posts"]["/api/preview"]["expected_digest"] == _EXTERNAL_DIGEST
    assert compared["badges"]["validate"] == "passed" and compared["saveOnlyDisabled"] is False

    applied = steps["applied"]
    assert applied["state"] == "uncertain" and applied["baselineDigest"] == _EXTERNAL_DIGEST
    assert applied["badges"]["backup"] == "unknown"
    assert applied["recovery"] == ["reconcile"] and applied["draftText"] == _RENDERED_TEXT

    reconciled = steps["reconciled"]
    assert reconciled["state"] == "dirty" and reconciled["draftText"] == _RENDERED_TEXT
    assert reconciled["reviewOpen"] is False and reconciled["reviewDisabled"] is False


def test_draft_flow_manual_toml_pauses_visual_editing_until_validated() -> None:
    typed = _RENDERED_TEXT + 'model = "gpt-x"\n'
    result = _run(
        [
            {"do": "type", "id": "tomlEditor", "value": typed, "name": "typed"},
            {"do": "edit", "name": "refused", "code": 'mutateVisual(() => setOverlayField("coder", "role", "agentroles.other"))'},
            {"do": "call", "name": "validated", "code": "validateDraft()"},
        ],
        {"/api/validate": [{"payload": _validation({'coder': {'role': 'agentroles.coder', 'model': 'gpt-x'}})}]},
    )
    steps = _steps(result)
    after_typing = steps["typed"]
    assert after_typing["state"] == "detached" and after_typing["detached"] is True
    assert after_typing["draftText"] == typed and after_typing["editorValue"] == typed
    assert after_typing["splitDisabled"] is True
    assert steps["refused"]["detached"] is True and steps["refused"]["splitDisabled"] is True

    validated = steps["validated"]
    assert "callSkipped" not in validated
    assert validated["detached"] is False and validated["splitDisabled"] is False
    assert validated["state"] == "dirty" and validated["draftText"] == typed
    assert validated["posts"]["/api/validate"]["text"] == typed


_CONFLICT = {"status": 409, "payload": {"status": "conflict", "error": "changed outside", "current_digest": _EXTERNAL_DIGEST}}
_EXTERNAL = _config(_CONFIG_TEXT + "# external\n", _EXTERNAL_DIGEST)


def test_draft_flow_overlapping_recovery_for_the_same_review_is_ignored() -> None:
    result = _run(
        [
            {"do": "edit", "name": "edit", "code": _EDIT},
            {"do": "await_render", "name": "rendered"},
            {"do": "call", "name": "conflict", "code": "openReview()"},
            {"do": "start", "name": "started", "wait": 0, "code": "reloadCurrentAndCompare()"},
            {"do": "call", "name": "again", "wait": 0, "code": "reloadCurrentAndCompare()"},
            {"do": "release", "name": "released"},
        ],
        {
            "/api/config": [{"payload": _config()}, {"defer": True, "payload": _EXTERNAL}],
            "/api/preview": [_CONFLICT, {"payload": _preview(_EXTERNAL_DIGEST)}],
        },
    )
    steps = _steps(result)
    # Init plus the first recovery: a second click for the same review issues nothing.
    assert steps["again"]["requests"].count("/api/config") == 2
    released = steps["released"]
    assert released["baselineDigest"] == _EXTERNAL_DIGEST and released["reviewOpen"] is True
    assert released["posts"]["/api/preview"]["expected_digest"] == _EXTERNAL_DIGEST
    assert released["badges"]["validate"] == "passed" and released["state"] == "dirty"


def test_draft_flow_recovery_landing_after_close_and_edit_commits_nothing() -> None:
    typed = _RENDERED_TEXT + "# newer edit\n"
    result = _run(
        [
            {"do": "edit", "name": "edit", "code": _EDIT},
            {"do": "await_render", "name": "rendered"},
            {"do": "call", "name": "conflict", "code": "openReview()"},
            {"do": "start", "name": "started", "wait": 0, "code": "reloadCurrentAndCompare()"},
            {"do": "call", "name": "closed", "wait": 0, "code": "closeReview()"},
            {"do": "type", "id": "tomlEditor", "value": typed, "name": "edited", "wait": 0},
            {"do": "release", "name": "released"},
        ],
        {
            "/api/config": [{"payload": _config()}, {"defer": True, "payload": _EXTERNAL}],
            "/api/preview": [_CONFLICT],
        },
    )
    steps = _steps(result)
    assert steps["edited"]["reviewOpen"] is False and steps["edited"]["draftText"] == typed
    released = steps["released"]
    # The late re-read belongs to a review that no longer exists: baseline, candidate and draft stay as they are.
    assert released["baselineDigest"] == _DIGEST and released["draftText"] == typed
    assert released["editorValue"] == typed and released["reviewOpen"] is False
    assert released["state"] == "conflict" and released["detached"] is True
    assert released["requests"].count("/api/preview") == 1
