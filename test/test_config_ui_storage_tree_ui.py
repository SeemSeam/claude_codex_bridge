"""Behavioral checks for the storage tree UI embedded in the config panel page.

The inline page script runs in Node against a minimal DOM stub; every scenario drives real
handlers and inspects the requests the page sends to /api/storage/tree/{action}.
"""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from cli.services.config_ui import config_ui_asset_path

_TOKEN = "r" * 43
_BUSY = "Another storage operation is already in progress. Try again shortly."
_CANCELED = "Canceled. Nothing was deleted."
_EXPIRED = "The review expired before you confirmed. Nothing was deleted; review again."
_STALE = "The scan changed. Nothing was deleted; rescan and review again."
_INVALID = "Retention must be a whole number of days from 1 to 3650 and keep-latest a whole number from 1 to 1000."
_NETWORK = "The storage request failed. Nothing was deleted; check the connection and try again."
_ENV_HINT = "CCB_HISTORY_PROJECTS"


def _item(index: int, **overrides: object) -> dict[str, object]:
    item: dict[str, object] = {
        "id": f"{index:032x}",
        "kind": "history",
        "category": "history",
        "provider": "codex",
        "modified_at": "2026-12-01T00:00:00Z",
        "size_bytes": 1024,
        "status": "eligible",
        "latest": False,
        "current": False,
        "pinned": False,
    }
    item.update(overrides)
    return item


def _cache_item(index: int, **overrides: object) -> dict[str, object]:
    overrides.setdefault("category", "claude_tool_cache")
    return _item(index, kind="cache", provider="claude", modified_at=None, **overrides)


def _agent(name: str | None, items: list[dict[str, object]], **overrides: object) -> dict[str, object]:
    agent: dict[str, object] = {"name": name, "allocated_bytes": 4096, "issue": None, "items": items}
    agent.update(overrides)
    return agent


def _scan(scan_id: str, agents: list[dict[str, object]], mode: str = "age", days: int = 7, keep: int = 1, **extra: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "scan_id": scan_id,
        "policy": {"mode": mode, "retention_days": days if mode == "age" else 0, "keep_last": keep},
        "allocated_bytes": 100000,
        "partial": False,
        "excluded_count": 0,
        "projects": [{"key": "current", "label": "demo", "allocated_bytes": 100000, "issue": None, "agents": agents}],
        "reminder": None,
        "auto_check": True,
        "threshold_gb": 10,
        "can_authorize": False,
    }
    payload.update(extra)
    return {"payload": payload}


def _review(count: int = 2, latest: int = 0) -> dict[str, object]:
    return {
        "payload": {
            "token": _TOKEN,
            "count": count,
            "logical_bytes": count * 1024,
            "projects": 1,
            "agents": 1,
            "latest_count": latest,
            "history_count": count,
            "cache_count": 0,
            "log_count": 0,
        }
    }


def _fail(status: int, error: str) -> dict[str, object]:
    return {"status": status, "error": error}


def _pair(step: dict[str, object], action: str) -> dict[str, object]:
    matches = [request["body"] for request in step["requests"] if request["action"] == action]
    assert matches, f"no {action} request"
    return matches[-1]


_TREE_UI_RUNNER_JS = r"""
const fs = require("fs");
const vm = require("vm");

const html = fs.readFileSync(process.argv[1], "utf8");
const scenario = JSON.parse(process.argv[2]);
const scriptSource = html.match(/<script>([\s\S]*?)<\/script>/)[1];

function makeClassList() {
  const set = new Set();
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

function makeElement(tag = "div", id = "") {
  const attrs = Object.create(null);
  const listeners = Object.create(null);
  const children = [];
  const el = {
    tagName: String(tag).toUpperCase(),
    id,
    hidden: /\bhidden\b/.test((html.match(new RegExp(`<[^>]*id="${id}"[^>]*>`)) || [""])[0]),
    disabled: false,
    checked: false,
    indeterminate: false,
    value: "",
    textContent: "",
    innerHTML: "",
    className: "",
    src: "",
    rel: "",
    type: "",
    content: "",
    dataset: Object.create(null),
    style: Object.create(null),
    classList: makeClassList(),
    options: children,
    children,
    setAttribute(name, value) { attrs[name] = String(value); },
    getAttribute(name) { return Object.prototype.hasOwnProperty.call(attrs, name) ? attrs[name] : null; },
    append(...nodes) { children.push(...nodes); },
    replaceChildren(...nodes) { children.length = 0; children.push(...nodes); },
    focus() {},
    open: false,
    showModal() { this.open = true; },
    close() { this.open = false; },
    addEventListener(type, fn) {
      if (!listeners[type]) listeners[type] = [];
      listeners[type].push(fn);
    },
    async dispatch(type, event = {}) {
      for (const fn of listeners[type] || []) {
        await fn({ target: el, currentTarget: el, ...event });
      }
    },
    querySelector() { return null; },
    querySelectorAll() { return []; },
    closest() { return null; }
  };
  return el;
}

const elements = new Map();
function getEl(id) {
  if (!elements.has(id)) elements.set(id, makeElement("div", id));
  return elements.get(id);
}

const brandIcon = makeElement("img", "__brandIcon");
const docListeners = Object.create(null);
const observers = [];
class FakeObserver {
  constructor(callback) { this.callback = callback; this.disconnected = false; observers.push(this); }
  observe() {}
  disconnect() { this.disconnected = true; }
}
const documentObj = {
  head: makeElement("head"),
  body: makeElement("body"),
  documentElement: makeElement("html"),
  title: "",
  activeElement: null,
  createElement(tag) { return makeElement(tag); },
  getElementById(id) { return getEl(id); },
  querySelector(selector) { return selector === ".brand-icon" ? brandIcon : null; },
  querySelectorAll() { return []; },
  addEventListener(type, fn) {
    if (!docListeners[type]) docListeners[type] = [];
    docListeners[type].push(fn);
  }
};

const safeSetTimeout = (fn, ms) => {
  const id = globalThis.setTimeout(fn, ms);
  if (id && typeof id.unref === "function") id.unref();
  return id;
};

let sandbox = null;
function toRealm(value) {
  return vm.runInContext("JSON.parse", sandbox)(JSON.stringify(value));
}

const requests = [];
let pendingFetches = 0;
let deferred = null;

function okResponse(payload) {
  return { ok: true, status: 200, statusText: "OK", async json() { return toRealm(payload); } };
}

function respond(action, options) {
  const queue = (scenario.responders || {})[action] || [];
  const spec = queue.length ? queue.shift() : null;
  if (!spec) {
    return Promise.resolve(okResponse(action === "review" ? { token: "r".repeat(43), count: 1, logical_bytes: 1024 } : { ok: true }));
  }
  if (spec.defer) {
    return new Promise((resolve, reject) => {
      deferred = {
        release() { deferred = null; resolve(okResponse({})); }
      };
      if (options && options.signal) {
        options.signal.addEventListener("abort", () => {
          deferred = null;
          const err = new Error("Aborted");
          err.name = "AbortError";
          reject(err);
        });
      }
    });
  }
  if (spec.network) {
    return Promise.reject(new TypeError("network failure"));
  }
  const status = spec.status || 200;
  return Promise.resolve({
    ok: status < 400,
    status,
    statusText: "Error",
    async json() { return toRealm(spec.error ? { status: "error", error: spec.error } : spec.payload || {}); }
  });
}

const windowObj = {
  location: { href: "http://127.0.0.1:43123/?token=test-token", search: "?token=test-token", protocol: "http:" },
  history: {
    replaceState(_state, _title, nextUrl) {
      if (nextUrl) {
        const parsed = new URL(String(nextUrl), windowObj.location.href);
        windowObj.location.href = parsed.toString();
        windowObj.location.search = parsed.search;
      }
    }
  },
  matchMedia() { return { matches: false, addEventListener() {}, addListener() {} }; },
  setTimeout: safeSetTimeout,
  clearTimeout: globalThis.clearTimeout,
  document: documentObj,
  navigator: { languages: ["en-US"], language: "en-US" },
  localStorage: { getItem() { return null; }, setItem() {} },
  getComputedStyle() { return { getPropertyValue() { return ""; } }; },
  URL,
  URLSearchParams,
  AbortController,
  async fetch(url, options) {
    const parsed = new URL(String(url), windowObj.location.href);
    if (!parsed.pathname.startsWith("/api/storage/tree/")) {
      if (parsed.pathname === "/api/theme") {
        return okResponse({ theme: "system", available_themes: ["system", "dark", "light"] });
      }
      if (parsed.pathname === "/api/capabilities") {
        return okResponse({ providers: [] });
      }
      if (parsed.pathname === "/api/config") {
        return { ok: false, status: 500, statusText: "Skipped", async json() { return toRealm({ error: "skipped" }); } };
      }
      throw new Error(`unexpected fetch path: ${parsed.pathname}`);
    }
    const action = parsed.pathname.slice("/api/storage/tree/".length);
    requests.push({ action, body: JSON.parse((options && options.body) || "{}") });
    pendingFetches += 1;
    try {
      return await respond(action, options);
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
  setTimeout: safeSetTimeout,
  clearTimeout: globalThis.clearTimeout,
  console,
  ...(scenario.watch ? { IntersectionObserver: FakeObserver } : {})
});

function flush() {
  return new Promise((resolve) => globalThis.setImmediate(resolve));
}

async function settle() {
  for (let attempt = 0; attempt < 200; attempt += 1) {
    await flush();
    if (!pendingFetches) return;
  }
  throw new Error("requests did not settle");
}

function parseItems(htmlText) {
  const items = {};
  const re = /<input type="checkbox" class="stree-check" id="treeItemCheck-([^"]+)"([^>]*)>/g;
  let match;
  while ((match = re.exec(htmlText)) !== null) {
    items[match[1]] = { checked: /\schecked/.test(match[2]), disabled: /\sdisabled/.test(match[2]) };
  }
  return items;
}

function parseNodeRows(htmlText) {
  const rows = {};
  const re = /<header class="stree-node stree-\w+" id="treeNodeRow-(\w+)" data-node="\w+" data-check="(\w+)">/g;
  let match;
  while ((match = re.exec(htmlText)) !== null) rows[match[1]] = match[2];
  return rows;
}

function snapshot() {
  const block = getEl("storageTreeBlock");
  const bodyHtml = getEl("treeBody").innerHTML;
  const dialog = getEl("treeDialog");
  const status = getEl(dialog.open ? "treePlanStatus" : "treeStatus");
  const nodes = {};
  const nodeCounts = {};
  const itemStubs = {};
  const ids = [...elements.keys()];
  ids.forEach((id) => {
    if (id.startsWith("treeNodeCheck-")) {
      const el = elements.get(id);
      nodes[id.slice(14)] = { checked: el.checked, indeterminate: el.indeterminate, disabled: el.disabled };
    } else if (id.startsWith("treeNodeCount-")) {
      nodeCounts[id.slice(14)] = elements.get(id).textContent;
    } else if (id.startsWith("treeItemCheck-")) {
      const el = elements.get(id);
      itemStubs[id.slice(14)] = { checked: el.checked, disabled: el.disabled };
    }
  });
  return {
    requests: requests.map((request) => ({ action: request.action, body: request.body })),
    lang: documentObj.documentElement.lang,
    status: status.textContent,
    statusColor: status.style.color || "",
    view: dialog.open ? dialog.dataset.view : "",
    scope: getEl("treeScopeList").innerHTML,
    mixed: Boolean(getEl("scope-p0").indeterminate),
    optionsDisabled: getEl("treeOptionsBtn").disabled,
    summary: getEl("treeScopeSummary").textContent,
    policyHidden: getEl("treePolicy").hidden,
    stale: block.classList.contains("stale"),
    retryHidden: getEl("treeRetryBtn").hidden,
    busy: block.getAttribute("aria-busy"),
    notice: getEl(dialog.open ? "treeNotice" : "treeInventoryNotice").textContent,
    noticeHidden: getEl("treeNotice").hidden,
    reminderHidden: getEl("treeReminder").hidden,
    reminderText: getEl("treeReminderText").textContent,
    hint: getEl("treeProjectsHint").textContent,
    hintHidden: getEl("treeProjectsHint").hidden,
    policy: { mode: ["age", "count", "latest", "manual", "clear_all"].find(m => getEl("treeMode-" + m).checked), days: getEl("treeDaysInput").value, keep: getEl("treeKeepInput").value },
    daysHidden: getEl("treeDaysField").hidden,
    keepHidden: getEl("treeKeepField").hidden,
    policyHint: getEl("treePolicyHint").textContent,
    kinds: {
      history: getEl("treeKindHistory").disabled,
      cache: getEl("treeKindCache").disabled,
      log: getEl("treeKindLog").disabled
    },
    buttons: {
      rescanDisabled: getEl("treeRescanBtn").disabled,
      cancelHidden: getEl(dialog.open ? "treeCloseBtn" : "treeCancelBtn").hidden,
      reviewDisabled: getEl("treeReviewBtn").disabled,
      reviewText: getEl("treeReviewBtn").textContent,
      selectAllDisabled: getEl("treeSelectAllBtn").disabled,
      selectNoneDisabled: getEl("treeSelectNoneBtn").disabled,
      saveDisabled: getEl("treeSaveSettingsBtn").disabled,
      authorizeHidden: getEl("treeAuthorizeBtn").hidden,
      snoozeDisabled: getEl("treeSnoozeBtn").disabled
    },
    totals: {
      allocated: getEl("treeAllocated").textContent,
      selected: getEl("treeSelected").textContent
    },
    bodyHidden: getEl("treeBody").hidden,
    bodyHtml,
    nodeRows: parseNodeRows(bodyHtml),
    renderedItems: parseItems(bodyHtml),
    nodes,
    nodeCounts,
    itemStubs,
    confirm: {
      hidden: getEl("treeConfirmPanel").hidden,
      title: getEl("treeDialogTitle").textContent,
      body: getEl("treeConfirmBody").textContent,
      breakdown: getEl("treeConfirmBreakdown").textContent,
      latest: getEl("treeConfirmLatest").textContent,
      latestHidden: getEl("treeConfirmLatest").hidden,
      ackRowHidden: getEl("treeConfirmAckRow").hidden,
      deleteDisabled: getEl("treeConfirmDelete").disabled
    },
    authorize: {
      hidden: getEl("treeAuthorizePanel").hidden
    },
    report: { hidden: getEl("treeReport").hidden, text: getEl("treeReport").textContent },
    settings: { autoCheck: getEl("treeAutoCheck").checked, threshold: getEl("treeThresholdInput").value }
  };
}

function bodyTarget(dataset, className, checked) {
  const target = { dataset, checked: Boolean(checked), disabled: false, closest(selector) { return selector === className ? target : null; } };
  return target;
}

(async () => {
  vm.runInContext(scriptSource, sandbox);
  await settle();
  const scope = (key, checked) => getEl("treeScopeList").dispatch("change", { target: bodyTarget({scope:key}, ".stree-check", checked) });
  async function openPlan() {
    for (const key of scenario.projectKeys) await scope(key, true);
    await getEl("treeOptionsBtn").dispatch("click");
    await settle();
  }
  if (scenario.startInPlan) await openPlan();
  const outputs = { initial: snapshot(), steps: [] };
  for (const step of scenario.steps) {
    let inFlight = null;
    if (step.action === "visit") {
      const observer = observers[observers.length - 1];
      observer.callback([{ isIntersecting: step.visible !== false }]);
    } else if (step.action === "scope") {
      await scope(step.node, step.checked);
    } else if (step.action === "scope_search") {
      getEl("treeScopeSearch").value = step.value;
      await getEl("treeScopeSearch").dispatch("input");
    } else if (step.action === "open_plan") {
      await openPlan();
    } else if (step.action === "rescan") {
      await getEl("treeRetryBtn").dispatch("click");
    } else if (step.action === "cancel_scan") {
      const pending = getEl("treeMode-count");
      pending.checked = true;
      const request = pending.dispatch("change");
      await flush();
      await flush();
      inFlight = snapshot();
      await getEl("treeCloseBtn").dispatch("click");
      await request;
    } else if (step.action === "set_lang") {
      getEl("languageSelect").value = step.lang;
      await getEl("languageSelect").dispatch("change");
    } else if (step.action === "set_mode") {
      const radio = getEl("treeMode-" + step.value);
      radio.checked = true;
      await radio.dispatch("change");
    } else if (step.action === "set_days") {
      getEl("treeDaysInput").value = step.value;
      await getEl("treeDaysInput").dispatch("change");
    } else if (step.action === "set_keep") {
      getEl("treeKeepInput").value = step.value;
      await getEl("treeKeepInput").dispatch("change");
    } else if (step.action === "preset") {
      await getEl("treeDaysPresets").dispatch("click", { target: bodyTarget({ days: String(step.days) }, "[data-days]", false) });
    } else if (step.action === "search") {
      getEl("treeSearchInput").value = step.value;
      await getEl("treeSearchInput").dispatch("input");
    } else if (step.action === "kind") {
      const el = getEl("treeKind" + step.kind[0].toUpperCase() + step.kind.slice(1));
      el.checked = step.checked;
      await el.dispatch("change");
    } else if (step.action === "click") {
      await getEl(step.id).dispatch("click");
    } else if (step.action === "change") {
      const el = getEl(step.id);
      if (step.checked !== undefined) el.checked = step.checked;
      await el.dispatch("change");
    } else if (step.action === "set") {
      const el = getEl(step.id);
      if (step.value !== undefined) el.value = step.value;
      if (step.checked !== undefined) el.checked = step.checked;
    } else if (step.action === "tick_item") {
      await getEl("treeBody").dispatch("change", { target: bodyTarget({ id: step.id }, ".stree-check", step.checked) });
    } else if (step.action === "tick_node") {
      await getEl("treeBody").dispatch("change", { target: bodyTarget({ node: step.node }, ".stree-check", step.checked) });
    } else if (step.action === "toggle_node") {
      await getEl("treeBody").dispatch("click", { target: bodyTarget({ node: step.node }, ".stree-toggle", false) });
    } else if (step.action === "pin") {
      await getEl("treeBody").dispatch("click", { target: bodyTarget({ id: step.id }, ".stree-pin", false) });
    } else if (step.action === "escape") {
      await getEl("treeDialog").dispatch("cancel", {preventDefault() {}});
    } else if (step.action === "config_mutation") {
      vm.runInContext("noteConfigMutation()", sandbox);
    } else {
      throw new Error(`unknown scenario step action: ${step.action}`);
    }
    await settle();
    outputs.steps.push({ name: step.name, ...snapshot(), ...(inFlight ? { inFlight } : {}) });
  }
  process.stdout.write(JSON.stringify(outputs));
})().catch((err) => {
  process.stderr.write(String(err && err.stack ? err.stack : err) + "\n");
  process.exit(1);
});
"""


def _run(steps: list[dict[str, object]], *, scans: list[dict[str, object]], responders: dict[str, list[dict[str, object]]] | None = None, watch: bool = False, start_in_plan: bool = True) -> dict[str, object]:
    if not shutil.which("node"):
        pytest.skip("requires Node.js")
    all_responders = dict(responders or {})
    all_responders["plan"] = scans
    inventory = json.loads(json.dumps(scans[0]))
    project_keys = []
    index = 0
    for project in inventory["payload"]["projects"]:
        project_keys.append(f"p{index}")
        index += 1
        for agent in project["agents"]:
            agent["items"] = []
            if agent["name"] and not project["issue"] and not agent.get("readonly"):
                agent["target"] = f"target-{index}"
            index += 1
    all_responders.setdefault("overview", [inventory] * 3)
    scenario = {"steps": steps, "responders": all_responders, "watch": watch,
                "startInPlan": start_in_plan and not watch, "projectKeys": project_keys}
    result = subprocess.run(
        ["node", "-e", _TREE_UI_RUNNER_JS, str(config_ui_asset_path()), json.dumps(scenario)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, f"node runner failed:\nstdout={result.stdout}\nstderr={result.stderr}"
    return json.loads(result.stdout)


def _steps(result: dict[str, object]) -> dict[str, dict[str, object]]:
    return {step["name"]: step for step in result["steps"]}  # type: ignore[return-value]


def test_storage_tree_ui_scans_when_visited_and_preselects_ordinary_candidates() -> None:
    first, second, third = _item(1), _item(2, status="retained"), _cache_item(3)
    result = _run(
        [
            {"action": "visit", "name": "first_visit"},
            {"action": "visit", "name": "second_visit"},
            {"action": "scope", "node": "p0", "checked": True, "name": "select"},
            {"action": "scope_search", "value": "worker1", "name": "filter"},
            {"action": "click", "id": "treeOptionsBtn", "name": "open"},
            {"action": "kind", "kind": "cache", "checked": True, "name": "include"},
            {"action": "click", "id": "treeDetailsBtn", "name": "details"},
            {"action": "click", "id": "treeExpandBtn", "name": "expand"},
        ],
        scans=[_scan("scan-0001", [_agent("worker1", [first, second, third]), _agent("peer", []), _agent(None, [])])],
        watch=True,
    )
    initial = result["initial"]
    assert initial["requests"] == []
    assert initial["status"] == "Opening this section starts a scan."
    assert initial["bodyHidden"] is True

    visited = _steps(result)["first_visit"]
    assert visited["requests"] == [{"action": "overview", "body": {}}]
    assert visited["view"] == "" and visited["optionsDisabled"]
    assert visited["totals"]["allocated"] == "97.7 KiB"
    assert "worker1" in visited["scope"] and " checked" not in visited["scope"]
    assert visited["bodyHidden"]
    assert visited["renderedItems"] == {}
    assert _steps(result)["select"]["requests"] == visited["requests"]
    assert "peer" not in _steps(result)["filter"]["scope"]
    opened = _steps(result)["open"]
    assert opened["view"] == "options" and opened["bodyHidden"]
    assert _pair(opened, "plan") == {"targets": ["target-1"], "policy": {"mode": "age", "retention_days": 7, "keep_last": 1}}
    assert opened["totals"]["selected"] == "1 · 1.00 KiB"
    assert _steps(result)["include"]["totals"]["selected"] == "2 · 2.00 KiB"

    assert _steps(result)["second_visit"]["requests"] == visited["requests"]

    expanded = _steps(result)["expand"]
    assert expanded["renderedItems"] == {
        first["id"]: {"checked": True, "disabled": False},
        second["id"]: {"checked": False, "disabled": True},
        third["id"]: {"checked": True, "disabled": False},
    }
    assert 'id="treeItems-a1">' in expanded["bodyHtml"]
    assert "kept by policy" in expanded["bodyHtml"]
    assert "Claude rebuildable caches" in expanded["bodyHtml"]
    assert "candidate" in expanded["bodyHtml"]


def test_storage_tree_ui_manual_and_clear_all_never_preselect() -> None:
    first, second = _item(1), _item(2, latest=True)
    result = _run(
        [
            {"action": "set_mode", "value": "manual", "name": "manual"},
            {"action": "click", "id": "treeDetailsBtn", "name": "manual_details"},
            {"action": "tick_item", "id": first["id"], "checked": True, "name": "tick_one"},
            {"action": "escape", "name": "back"},
            {"action": "set_mode", "value": "clear_all", "name": "clear_all"},
            {"action": "click", "id": "treeDetailsBtn", "name": "clear_details"},
            {"action": "tick_item", "id": first["id"], "checked": True, "name": "item_tick_ignored"},
            {"action": "tick_node", "node": "a1", "checked": True, "name": "tick_agent"},
            {"action": "click", "id": "treeReviewBtn", "name": "review"},
            {"action": "change", "id": "treeConfirmAck", "checked": True, "name": "ack"},
            {"action": "click", "id": "treeConfirmDelete", "name": "execute"},
        ],
        scans=[
            _scan("scan-0001", [_agent("worker1", [first, second])]),
            _scan("scan-0002", [_agent("worker1", [first, second])], mode="manual"),
            _scan("scan-0003", [_agent("worker1", [first, second])], mode="clear_all", keep=0),
        ],
        responders={
            "review": [_review(2, latest=1)],
            "execute": [{"payload": {"deleted_count": 2, "deleted_bytes": 2048, "failed_count": 0, "skipped_count": 0, "partial": True, "issues": ["active"]}}],
        },
    )
    assert result["initial"]["totals"]["selected"] == "2 · 2.00 KiB"
    by_name = _steps(result)

    manual = by_name["manual"]
    assert _pair(manual, "plan")["policy"] == {"mode": "manual", "retention_days": 0, "keep_last": 1}
    assert manual["totals"]["selected"] == "0 · 0 B"
    assert manual["daysHidden"] and manual["keepHidden"]
    assert all(manual["kinds"].values())
    assert manual["buttons"]["selectAllDisabled"] is True
    assert by_name["manual_details"]["nodes"]["a1"] == {"checked": False, "indeterminate": False, "disabled": True}
    assert manual["buttons"]["reviewDisabled"] is True

    ticked = by_name["tick_one"]
    assert ticked["totals"]["selected"] == "1 · 1.00 KiB"
    assert ticked["nodes"]["a1"] == {"checked": False, "indeterminate": True, "disabled": True}
    assert ticked["buttons"]["reviewDisabled"] is False

    clearing = by_name["clear_all"]
    assert _pair(clearing, "plan")["policy"] == {"mode": "clear_all", "retention_days": 0, "keep_last": 0}
    assert clearing["totals"]["selected"] == "0 · 0 B"
    assert clearing["buttons"]["selectAllDisabled"] is True
    assert by_name["item_tick_ignored"]["totals"]["selected"] == "0 · 0 B"

    agent = by_name["tick_agent"]
    assert agent["totals"]["selected"] == "2 · 2.00 KiB"
    assert agent["nodes"]["a1"]["checked"] is True

    review = by_name["review"]
    assert _pair(review, "review") == {"scan_id": "scan-0003", "ids": [first["id"], second["id"]]}
    assert review["confirm"] == {
        "hidden": False,
        "title": "Permanently delete all eligible history of the ticked Agents?",
        "body": "Server-verified: 2 items, 2.00 KiB logical, across 1 projects and 1 Agents.",
        "breakdown": "2 history · 0 cache · 0 logs",
        "latest": "1 of them are the latest conversations of their Agent and Provider.",
        "latestHidden": False,
        "ackRowHidden": False,
        "deleteDisabled": True,
    }
    assert by_name["ack"]["confirm"]["deleteDisabled"] is False

    executed = by_name["execute"]
    assert _pair(executed, "execute") == {"token": _TOKEN, "confirm": True, "confirm_clear_all": True}
    assert executed["requests"][-2:] == [
        {"action": "execute", "body": {"token": _TOKEN, "confirm": True, "confirm_clear_all": True}},
        {"action": "overview", "body": {}},
    ]
    assert executed["confirm"]["hidden"] is True
    assert executed["report"]["hidden"] is False
    assert executed["report"]["text"] == (
        "Deleted 2 items, 2.00 KiB logical. Stopped: an Agent was running or had pending work. "
        "Removed items are not restored. Rescan to see what remains."
    )
    assert not executed["view"] and executed["optionsDisabled"]


def test_storage_tree_ui_refresh_keeps_exclusions_and_never_expands_silently() -> None:
    first, second, fresh = _item(1), _item(2), _item(3)
    result = _run(
        [
            {"action": "click", "id": "treeDetailsBtn", "name": "details"},
            {"action": "tick_item", "id": second["id"], "checked": False, "name": "exclude"},
            {"action": "escape", "name": "options"},
            {"action": "set_days", "value": "14", "name": "rescan_14"},
            {"action": "click", "id": "treeDetailsBtn", "name": "reopen"},
            {"action": "click", "id": "treeExpandBtn", "name": "expand"},
            {"action": "click", "id": "treeSelectAllBtn", "name": "select_all"},
            {"action": "escape", "name": "back"},
            {"action": "preset", "days": 30, "name": "preset_30"},
            {"action": "set_mode", "value": "count", "name": "count"},
            {"action": "set_mode", "value": "latest", "name": "latest_only"},
        ],
        scans=[
            _scan("scan-0001", [_agent("worker1", [first, second])]),
            _scan("scan-0002", [_agent("worker1", [first, second, fresh])], days=14),
            _scan("scan-0003", [_agent("worker1", [first, second, fresh])], days=30),
            _scan("scan-0004", [_agent("worker1", [first, second, fresh])], mode="count", days=0),
        ],
    )
    by_name = _steps(result)
    excluded = by_name["exclude"]
    assert excluded["totals"]["selected"] == "1 · 1.00 KiB"
    assert excluded["nodeCounts"]["a1"] == "1 of 2 selected"
    assert excluded["noticeHidden"] is True

    refreshed = by_name["rescan_14"]
    assert _pair(refreshed, "plan")["policy"] == {"mode": "age", "retention_days": 14, "keep_last": 1}
    assert refreshed["stale"] is False
    assert refreshed["totals"]["selected"] == "1 · 1.00 KiB"
    assert "1 additional" in refreshed["notice"]

    expanded = by_name["expand"]
    assert expanded["renderedItems"] == {
        first["id"]: {"checked": True, "disabled": False},
        second["id"]: {"checked": False, "disabled": False},
        fresh["id"]: {"checked": False, "disabled": False},
    }
    assert expanded["itemStubs"][second["id"]]["checked"] is False

    selected = by_name["select_all"]
    assert selected["totals"]["selected"] == "3 · 3.00 KiB"
    assert selected["noticeHidden"] is True
    assert selected["nodes"]["a1"] == {"checked": True, "indeterminate": False, "disabled": False}

    assert _pair(by_name["preset_30"], "plan")["policy"] == {"mode": "age", "retention_days": 30, "keep_last": 1}
    assert by_name["preset_30"]["policy"]["days"] == "30"

    counted = by_name["count"]
    assert _pair(counted, "plan")["policy"] == {"mode": "count", "retention_days": 0, "keep_last": 1}
    assert counted["daysHidden"] and not counted["keepHidden"]
    assert by_name["latest_only"]["keepHidden"]
    assert all(r["body"]["targets"] == ["target-1"] for r in counted["requests"] if r["action"] == "plan")


def test_storage_tree_ui_review_cancel_and_execute_refresh() -> None:
    first, second = _item(1), _item(2)
    result = _run(
        [
            {"action": "click", "id": "treeReviewBtn", "name": "review"},
            {"action": "click", "id": "treeBackBtn", "name": "cancel"},
            {"action": "click", "id": "treeReviewBtn", "name": "review_again"},
            {"action": "click", "id": "treeConfirmDelete", "name": "execute"},
        ],
        scans=[_scan("scan-0001", [_agent("worker1", [first, second])]), _scan("scan-0002", [_agent("worker1", [first, second])])],
        responders={"review": [_review(2), _review(2)], "cancel": [{}], "execute": [{"payload": {"deleted_count": 2, "deleted_bytes": 2048}}]},
    )
    by_name = _steps(result)
    reviewed = by_name["review"]
    assert _pair(reviewed, "review") == {"scan_id": "scan-0001", "ids": [first["id"], second["id"]]}
    assert reviewed["confirm"] == {
        "hidden": False,
        "title": "Permanently delete the reviewed items?",
        "body": "Server-verified: 2 items, 2.00 KiB logical, across 1 projects and 1 Agents.",
        "breakdown": "2 history · 0 cache · 0 logs",
        "latest": "",
        "latestHidden": True,
        "ackRowHidden": True,
        "deleteDisabled": False,
    }
    assert reviewed["buttons"]["reviewDisabled"] and all(reviewed["kinds"].values())

    canceled = by_name["cancel"]
    assert _pair(canceled, "cancel") == {"token": _TOKEN}
    assert canceled["confirm"]["hidden"] is True
    assert canceled["status"] == _CANCELED
    assert canceled["stale"] is False
    assert canceled["buttons"]["reviewDisabled"] is False

    executed = by_name["execute"]
    assert _pair(executed, "execute") == {"token": _TOKEN, "confirm": True, "confirm_clear_all": False}
    assert executed["requests"][-1] == {"action": "overview", "body": {}}
    assert executed["report"]["text"] == "Deleted 2 items, 2.00 KiB logical."
    assert executed["confirm"]["hidden"] is True


def test_storage_tree_ui_expired_review_and_stale_scan_block_execution() -> None:
    first, second = _item(1), _item(2)
    result = _run(
        [
            {"action": "click", "id": "treeReviewBtn", "name": "review"},
            {"action": "click", "id": "treeConfirmDelete", "name": "expired"},
            {"action": "open_plan", "name": "again"},
            {"action": "click", "id": "treeReviewBtn", "name": "review_stale"},
        ],
        scans=[
            _scan("scan-0001", [_agent("worker1", [first, second])]),
            _scan("scan-0002", [_agent("worker1", [first, second])]),
        ],
        responders={"review": [_review(2), _fail(409, "stale")], "execute": [_fail(409, "preview_expired")]},
    )
    by_name = _steps(result)
    expired = by_name["expired"]
    assert expired["confirm"]["hidden"] is True
    assert expired["requests"][-1] == {"action": "overview", "body": {}}
    assert expired["stale"] is False
    # The rescan must not wash the failure out.
    assert expired["report"] == {"hidden": False, "text": _EXPIRED}
    assert expired["view"] == "" and expired["optionsDisabled"]

    stale = by_name["review_stale"]
    assert stale["status"] == _STALE
    assert stale["stale"] is True
    assert not stale["retryHidden"]
    assert stale["statusColor"] == "var(--red)"
    assert stale["buttons"]["reviewDisabled"] is True
    assert stale["confirm"]["hidden"] is True


def test_storage_tree_ui_invalid_policy_busy_and_network_failures() -> None:
    first, second = _item(1), _item(2)
    scan = _scan("scan-0001", [_agent("worker1", [first, second])])
    result = _run(
        [
            {"action": "set_days", "value": "8", "name": "busy"},
            {"action": "rescan", "name": "recovered"},
            {"action": "set_days", "value": "abc", "name": "invalid"},
            {"action": "set_days", "value": "7", "name": "valid_again"},
            {"action": "set_days", "value": "8", "name": "offline"},
            {"action": "rescan", "name": "back"},
        ],
        scans=[scan, _fail(409, "busy"), _scan("scan-0002", [_agent("worker1", [first, second])], days=8), scan, {"network": True}, _scan("scan-0003", [_agent("worker1", [first, second])], days=8)],
    )
    by_name = _steps(result)
    busy = by_name["busy"]
    assert busy["status"] == _BUSY
    assert busy["stale"] is True
    assert busy["buttons"]["reviewDisabled"] is True
    assert by_name["recovered"]["stale"] is False

    invalid = by_name["invalid"]
    assert len(invalid["requests"]) == len(by_name["recovered"]["requests"])
    assert invalid["policyHint"] == _INVALID
    assert invalid["stale"] is True
    assert invalid["buttons"]["reviewDisabled"] is True

    valid = by_name["valid_again"]
    assert _pair(valid, "plan")["policy"] == {"mode": "age", "retention_days": 7, "keep_last": 1}
    assert valid["stale"] is False

    assert by_name["offline"]["status"] == _NETWORK
    assert by_name["offline"]["stale"] is True
    assert by_name["back"]["stale"] is False


def test_storage_tree_ui_cancel_in_flight_scan_marks_stale() -> None:
    scan = _scan("scan-0001", [_agent("worker1", [_item(1), _item(2)])])
    result = _run(
        [{"action": "cancel_scan", "name": "canceled"}, {"action": "rescan", "name": "again"}],
        scans=[scan, {"defer": True}, _scan("scan-0002", [_agent("worker1", [_item(1)])], mode="count", days=0)],
    )
    by_name = _steps(result)
    in_flight = by_name["canceled"]["inFlight"]
    assert in_flight["busy"] == "true"
    assert in_flight["status"] == "Checking selected Agents…"
    assert in_flight["buttons"] == {
        "rescanDisabled": True,
        "cancelHidden": False,
        "reviewDisabled": True,
        "reviewText": "Review 2 selected…",
        "selectAllDisabled": True,
        "selectNoneDisabled": True,
        "saveDisabled": True,
        "authorizeHidden": True,
        "snoozeDisabled": True,
    }
    canceled = by_name["canceled"]
    assert canceled["status"] == "Scan canceled. The previous figures may be outdated; rescan before reviewing."
    assert canceled["busy"] == "false"
    assert canceled["stale"] is True
    assert canceled["buttons"]["reviewDisabled"] is True
    assert by_name["again"]["stale"] is False


def test_storage_tree_ui_pin_settings_snooze_and_authorize_rescan() -> None:
    first = _item(1)
    scan = _scan("scan-0002", [_agent("worker1", [first])])
    result = _run(
        [
            {"action": "click", "id": "treeSnoozeBtn", "name": "snooze"},
            {"action": "click", "id": "treeAuthorizeBtn", "name": "open_authorize"},
            {"action": "escape", "name": "escape_authorize"},
            {"action": "click", "id": "treeAuthorizeBtn", "name": "reopen_authorize"},
            {"action": "click", "id": "treeAuthorizeConfirm", "name": "authorize"},
            {"action": "open_plan", "name": "options"},
            {"action": "click", "id": "treeDetailsBtn", "name": "details"},
            {"action": "click", "id": "treeExpandBtn", "name": "expand"},
            {"action": "pin", "id": first["id"], "name": "pin"},
            {"action": "escape", "name": "back"},
            {"action": "set_mode", "value": "manual", "name": "manual"},
            {"action": "escape", "name": "close"},
            {"action": "click", "id": "treeSettingsBtn", "name": "settings"},
            {"action": "set", "id": "treeAutoCheck", "checked": False, "name": "auto_check_off"},
            {"action": "set", "id": "treeThresholdInput", "value": "20", "name": "threshold"},
            {"action": "click", "id": "treeSaveSettingsBtn", "name": "save"},
            {"action": "click", "id": "treeSettingsBtn", "name": "saved_settings"},
        ],
        scans=[scan, scan, _scan("scan-0005", [_agent("worker1", [first])], mode="manual")],
        start_in_plan=False,
        responders={"snooze": [{}], "authorize": [{}], "pin": [{}], "settings": [{}], "overview": [
            _scan("scan-0001", [_agent("worker1", [], target="target-1")], reminder="large", excluded_count=2, can_authorize=True),
            _scan("scan-0002", [_agent("worker1", [], target="target-2")]),
            _scan("scan-0004", [_agent("worker1", [], target="target-3")], auto_check=False, threshold_gb=20),
        ]},
    )
    initial = result["initial"]
    assert _steps(result)["settings"]["settings"] == {"autoCheck": True, "threshold": "10"}
    assert initial["reminderHidden"] is False
    assert "10 GiB" in initial["reminderText"]
    assert "2 registered projects were excluded (untrusted, missing or unsafe)." in initial["notice"]
    assert initial["buttons"]["authorizeHidden"] is False
    assert "stopped projects" in initial["hint"]

    by_name = _steps(result)
    assert by_name["snooze"]["requests"][-1] == {"action": "snooze", "body": {}}
    assert by_name["snooze"]["reminderHidden"] is True

    assert by_name["open_authorize"]["authorize"]["hidden"] is False
    escaped = by_name["escape_authorize"]
    assert escaped["authorize"]["hidden"] is True
    assert escaped["requests"] == by_name["open_authorize"]["requests"]

    authorized = by_name["authorize"]
    assert authorized["requests"][-2:] == [{"action": "authorize", "body": {}}, {"action": "overview", "body": {}}]
    assert authorized["authorize"]["hidden"] is True
    assert authorized["buttons"]["authorizeHidden"] is True
    assert _ENV_HINT in authorized["hint"]

    pinned = by_name["pin"]
    assert pinned["requests"][-2:] == [
        {"action": "pin", "body": {"scan_id": "scan-0002", "id": first["id"], "pinned": True}},
        {"action": "plan", "body": {"targets": ["target-2"], "policy": {"mode": "age", "retention_days": 7, "keep_last": 1}}},
    ]
    assert pinned["stale"] is False

    saved = by_name["save"]
    assert saved["requests"][-2:] == [
        {"action": "settings", "body": {"mode": "age", "retention_days": 7, "keep_last": 1, "auto_check": False, "threshold_gb": 20}},
        {"action": "overview", "body": {}},
    ]
    assert by_name["saved_settings"]["settings"] == {"autoCheck": False, "threshold": "20"}
    assert _pair(by_name["manual"], "plan")["policy"]["mode"] == "manual"
    assert by_name["manual"]["buttons"]["saveDisabled"]


def test_storage_tree_ui_config_mutation_drops_review_and_refreshes() -> None:
    scan = _scan("scan-0001", [_agent("worker1", [_item(1), _item(2)])])
    result = _run(
        [
            {"action": "click", "id": "treeReviewBtn", "name": "review"},
            {"action": "config_mutation", "name": "mutation"},
        ],
        scans=[scan, scan],
        responders={"review": [_review(2)]},
    )
    by_name = _steps(result)
    assert by_name["review"]["confirm"]["hidden"] is False
    mutated = by_name["mutation"]
    assert mutated["confirm"]["hidden"] is True
    assert mutated["requests"][-1] == {"action": "overview", "body": {}}
    assert [request["action"] for request in mutated["requests"]] == ["overview", "plan", "review", "overview"]
    assert mutated["stale"] is False


def test_storage_tree_ui_search_and_category_filters() -> None:
    first, second, cache = _item(1, provider="codex"), _item(2, provider="gemini"), _cache_item(3)
    scan = _scan("scan-0001", [_agent("worker1", [first, cache]), _agent("worker2", [second])])
    result = _run(
        [
            {"action": "kind", "kind": "cache", "checked": True, "name": "include"},
            {"action": "click", "id": "treeDetailsBtn", "name": "details"},
            {"action": "search", "value": "gemini", "name": "search"},
            {"action": "click", "id": "treeReviewBtn", "name": "review_match"},
            {"action": "escape", "name": "cancel"},
            {"action": "search", "value": "zzz", "name": "no_match"},
            {"action": "click", "id": "treeSelectAllBtn", "name": "select_all_hidden"},
            {"action": "search", "value": "gemini", "name": "search_again"},
            {"action": "click", "id": "treeSelectNoneBtn", "name": "select_none"},
            {"action": "search", "value": "", "name": "clear"},
            {"action": "escape", "name": "back"},
            {"action": "kind", "kind": "cache", "checked": False, "name": "hide_cache"},
            {"action": "click", "id": "treeDetailsBtn", "name": "second"},
            {"action": "tick_node", "node": "a1", "checked": False, "name": "untick_agent"},
            {"action": "escape", "name": "back_again"},
            {"action": "kind", "kind": "cache", "checked": True, "name": "show_cache"},
            {"action": "click", "id": "treeDetailsBtn", "name": "third"},
            {"action": "click", "id": "treeSelectNoneBtn", "name": "deselect_all"},
        ],
        scans=[scan],
    )
    assert _steps(result)["include"]["totals"]["selected"] == "3 · 3.00 KiB"
    by_name = _steps(result)
    searched = by_name["search"]
    assert set(searched["nodeRows"]) == {"p0", "a2"}
    assert _pair(by_name["review_match"], "review")["ids"] == [second["id"]]
    assert searched["renderedItems"] == {second["id"]: {"checked": True, "disabled": False}}
    assert 'id="treeItems-a2">' in searched["bodyHtml"]

    empty = by_name["no_match"]
    assert empty["nodeRows"] == {}
    assert "No items match the current search or category filters." in empty["bodyHtml"]
    # Bulk actions only touch what is on screen: a search never selects what it hides.
    assert by_name["select_all_hidden"]["buttons"]["reviewDisabled"]

    narrowed = by_name["select_none"]
    assert narrowed["buttons"]["reviewDisabled"]
    assert narrowed["nodeCounts"]["a2"] == "0 of 1 selected"

    cleared = by_name["clear"]
    assert cleared["nodeRows"] == {"p0": "some", "a1": "all", "a2": "none"}
    assert cleared["nodes"]["p0"] == {"checked": False, "indeterminate": True, "disabled": False}

    # Hiding a kind drops its ticks instead of covering them.
    hidden = by_name["hide_cache"]
    assert hidden["totals"]["selected"] == "1 · 1.00 KiB"
    assert by_name["second"]["nodeCounts"]["a1"] == "1 of 1 selected"
    assert hidden["noticeHidden"] is True
    unticked = by_name["untick_agent"]
    assert unticked["totals"]["selected"] == "0 · 0 B"
    assert unticked["nodeCounts"]["a1"] == "0 of 1 selected"
    shown = by_name["show_cache"]
    assert by_name["third"]["nodeCounts"]["a1"] == "0 of 2 selected"
    assert shown["renderedItems"] == {}
    none = by_name["deselect_all"]
    assert none["totals"]["selected"] == "0 · 0 B"
    assert none["buttons"]["selectNoneDisabled"] is True
    assert none["buttons"]["reviewDisabled"] is True


def test_storage_tree_ui_clear_all_takes_whole_agents_even_while_searching() -> None:
    first, second, capped = _item(1, provider="codex"), _item(2, provider="gemini"), _item(3)
    result = _run(
        [
            {"action": "set_mode", "value": "clear_all", "name": "mode"},
            {"action": "click", "id": "treeDetailsBtn", "name": "details"},
            {"action": "search", "value": "codex", "name": "search"},
            {"action": "search", "value": "", "name": "clear"},
            {"action": "tick_node", "node": "a1", "checked": True, "name": "whole"},
            {"action": "search", "value": "codex", "name": "search_again"},
            {"action": "search", "value": "", "name": "restore"},
            {"action": "tick_node", "node": "a1", "checked": True, "name": "tick_agent"},
            {"action": "click", "id": "treeReviewBtn", "name": "review"},
        ],
        scans=[_scan("scan-0000", [_agent("worker1", [first, second]), _agent("capped", [capped])]),
               _scan("scan-0001", [_agent("worker1", [first, second]), _agent("capped", [capped], issue="limit")], mode="clear_all", keep=0)],
        responders={"review": [_review(2)]},
    )
    by_name = _steps(result)
    assert by_name["search"]["nodes"]["a1"]["disabled"]
    assert by_name["search_again"]["buttons"]["reviewDisabled"]
    assert by_name["search"]["renderedItems"] == {
        item["id"]: {"checked": False, "disabled": True} for item in (first, capped)
    }
    cleared = by_name["clear"]
    assert set(cleared["nodeRows"]) == {"p0", "a1", "a2"}
    # An Agent at the item limit cannot be cleared completely, so it is never offered.
    assert cleared["nodes"]["a2"] == {"checked": False, "indeterminate": False, "disabled": True}
    assert cleared["nodes"]["p0"] == {"checked": False, "indeterminate": False, "disabled": True}

    ticked = by_name["tick_agent"]
    assert ticked["totals"]["selected"] == "2 · 2.00 KiB"
    assert ticked["nodeCounts"]["a1"] == "2 of 2 selected"
    assert _pair(by_name["review"], "review") == {"scan_id": "scan-0001", "ids": [first["id"], second["id"]]}


def test_storage_tree_ui_project_nodes_toggle_their_own_agents() -> None:
    first, second, third = _item(1), _item(2), _item(3)
    scan = _scan("scan-0001", [_agent("worker1", [first, second])])
    scan["payload"]["projects"].append({"key": "p1", "label": "other", "allocated_bytes": None, "issue": None, "agents": [_agent("worker9", [third])]})
    result = _run(
        [
            {"action": "click", "id": "treeDetailsBtn", "name": "details"},
            {"action": "click", "id": "treeExpandBtn", "name": "expand"},
            {"action": "toggle_node", "node": "p2", "name": "fold"},
            {"action": "toggle_node", "node": "p2", "name": "open"},
            {"action": "tick_node", "node": "p2", "checked": False, "name": "untick_project"},
        ],
        scans=[scan],
    )
    by_name = _steps(result)
    assert 'id="treeAgents-p2" hidden' in by_name["fold"]["bodyHtml"]
    assert 'id="treeAgents-p2" hidden' not in by_name["open"]["bodyHtml"]
    unticked = by_name["untick_project"]
    assert unticked["totals"]["selected"] == "2 · 2.00 KiB"
    assert unticked["nodeCounts"]["a3"] == "0 of 1 selected"
    assert unticked["nodes"]["p2"] == {"checked": False, "indeterminate": False, "disabled": False}
    assert unticked["nodes"]["a1"] == {"checked": True, "indeterminate": False, "disabled": False}


def test_storage_tree_ui_failed_execute_keeps_its_error_over_the_rescan() -> None:
    first, second = _item(1), _item(2)
    scan = _scan("scan-0001", [_agent("worker1", [first, second])])
    result = _run(
        [
            {"action": "click", "id": "treeReviewBtn", "name": "review_ok"},
            {"action": "click", "id": "treeConfirmDelete", "name": "deleted"},
            {"action": "open_plan", "name": "again"},
            {"action": "click", "id": "treeReviewBtn", "name": "review_again"},
            {"action": "click", "id": "treeConfirmDelete", "name": "failed"},
        ],
        scans=[scan, scan, scan],
        responders={
            "review": [_review(2), _review(2)],
            "execute": [
                {"payload": {"deleted_count": 2, "deleted_bytes": 2048, "failed_count": 0, "skipped_count": 0, "partial": False, "issues": []}},
                {"status": 500, "error": "failed"},
            ],
        },
    )
    by_name = _steps(result)
    assert by_name["deleted"]["report"] == {"hidden": False, "text": "Deleted 2 items, 2.00 KiB logical."}
    failed = by_name["failed"]
    assert failed["report"] == {"hidden": False, "text": "Cleanup failed: the server could not complete the operation."}
    assert failed["requests"][-1] == {"action": "overview", "body": {}}
    assert not failed["view"] and failed["optionsDisabled"]


def test_storage_tree_ui_relabels_on_language_change() -> None:
    scan = _scan("scan-0001", [_agent("worker1", [_item(1), _item(2)])])
    result = _run(
        [{"action": "set_lang", "lang": "zh", "name": "zh"}, {"action": "click", "id": "treeDetailsBtn", "name": "details"},
         {"action": "set_lang", "lang": "en", "name": "en"}],
        scans=[scan],
    )
    by_name = _steps(result)
    zh = by_name["zh"]
    assert zh["lang"] == "zh-CN"
    assert zh["summary"] == "已选 1 个项目 · 1 个 Agent"
    assert zh["policyHint"].startswith("清理 7 天前的会话")
    assert by_name["details"]["nodeCounts"]["a1"] == "已选 2 / 2"
    assert zh["hint"].startswith("当前仅包含本项目")
    assert by_name["en"]["nodeCounts"]["a1"] == "2 of 2 selected"


def test_storage_tree_ui_escapes_labels_and_drops_invalid_items() -> None:
    valid = _item(1)
    scan = _scan(
        "scan-0001",
        [
            _agent(
                "<img src=x onerror=alert(1)>",
                [_item(2, id="short"), valid, _item(3, status="mystery"), {"id": valid["id"], "kind": "cache", "status": "eligible"}],
                issue="weird issue!",
                allocated_bytes=None,
            )
        ],
        **{"allocated_bytes": None},
    )
    scan["payload"]["projects"][0]["allocated_bytes"] = None
    result = _run([{"action": "click", "id": "treeDetailsBtn", "name": "expand"}], scans=[scan])
    expanded = _steps(result)["expand"]
    body_html = expanded["bodyHtml"]
    assert "&lt;img src=x onerror=alert(1)&gt;" in body_html
    assert "<img src=x" not in body_html
    assert expanded["renderedItems"] == {
        valid["id"]: {"checked": True, "disabled": False},
        _item(3)["id"]: {"checked": False, "disabled": True},
    }
    assert "unverified" in body_html
    assert "weird issue!" in body_html
    assert expanded["totals"]["allocated"] == "Unknown"
    assert ">Unknown</span>" in expanded["scope"]
    assert expanded["totals"]["selected"] == "1 · 1.00 KiB"
