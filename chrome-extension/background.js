const DEFAULT_WS_PORT = 8766;
const GROUP_TITLE = "Elora Agent";
const GROUP_COLOR = "cyan";

let ws = null;
let reconnectTimer = null;
let heartbeatTimer = null;
let backoffMs = 1000;
let connectionState = "disconnected"; // disconnected | connecting | connected
let activeAgentTabId = null;

// tabId -> { active: true, statusText: string, working: boolean, groupTitle: string }
const controlledTabs = new Map();

function getWsUrl(callback) {
  chrome.storage.local.get({ wsPort: DEFAULT_WS_PORT }, (cfg) => {
    const port = Number(cfg.wsPort) || DEFAULT_WS_PORT;
    callback(`ws://127.0.0.1:${port}`);
  });
}

function broadcastPopupState() {
  chrome.runtime.sendMessage(
    {
      type: "elora_popup_state",
      connectionState,
      controlledCount: controlledTabs.size,
      activeAgentTabId,
    },
    () => {
      void chrome.runtime.lastError;
    }
  );
}

function connectWs() {
  if (ws && (ws.readyState === WebSocket.OPEN || ws.readyState === WebSocket.CONNECTING)) {
    return;
  }
  if (reconnectTimer) {
    clearTimeout(reconnectTimer);
    reconnectTimer = null;
  }
  connectionState = "connecting";
  broadcastPopupState();

  getWsUrl((url) => {
    try {
      ws = new WebSocket(url);
    } catch (_err) {
      scheduleReconnect();
      return;
    }

    ws.onopen = () => {
      backoffMs = 1000;
      connectionState = "connected";
      broadcastPopupState();
      try {
        ws.send(
          JSON.stringify({
            type: "extension_hello",
            version: chrome.runtime.getManifest().version,
            controlledCount: controlledTabs.size,
          })
        );
      } catch (_e) {}
      if (heartbeatTimer) clearInterval(heartbeatTimer);
      heartbeatTimer = setInterval(() => {
        if (ws && ws.readyState === WebSocket.OPEN) {
          try {
            ws.send(JSON.stringify({ type: "extension_ping", ts: Date.now() }));
          } catch (_e) {}
        }
      }, 18000);
    };

    ws.onmessage = async (event) => {
      let msg;
      try {
        msg = JSON.parse(event.data);
      } catch (_e) {
        return;
      }
      if (!msg || typeof msg !== "object") return;
      if (msg.type === "extension_command") {
        const requestId = msg.requestId;
        let result;
        try {
          result = await handleCommand(msg.command, msg.args || {});
        } catch (err) {
          result = { ok: false, error: err ? String(err.message || err) : "Command failed" };
        }
        sendResult(requestId, result);
      }
    };

    ws.onclose = () => {
      cleanupSocket();
      scheduleReconnect();
    };

    ws.onerror = () => {
      cleanupSocket();
      scheduleReconnect();
    };
  });
}

function cleanupSocket() {
  if (heartbeatTimer) {
    clearInterval(heartbeatTimer);
    heartbeatTimer = null;
  }
  ws = null;
  connectionState = "disconnected";
  broadcastPopupState();
}

function scheduleReconnect() {
  if (reconnectTimer) return;
  const delay = backoffMs;
  backoffMs = Math.min(8000, Math.round(backoffMs * 1.6));
  reconnectTimer = setTimeout(() => {
    reconnectTimer = null;
    connectWs();
  }, delay);
}

function sendResult(requestId, result) {
  if (!ws || ws.readyState !== WebSocket.OPEN) return;
  try {
    ws.send(
      JSON.stringify({
        type: "extension_result",
        requestId,
        result,
      })
    );
  } catch (_e) {}
}

chrome.alarms.create("eloraKeepAlive", { periodInMinutes: 0.4 });
chrome.alarms.onAlarm.addListener((alarm) => {
  if (alarm.name === "eloraKeepAlive") {
    connectWs();
  }
});

chrome.runtime.onInstalled.addListener(() => {
  connectWs();
});

chrome.runtime.onStartup.addListener(() => {
  connectWs();
});

// Show "Controlled by Elora Agent" badge immediately whenever user switches onto an agent-controlled tab
chrome.tabs.onActivated.addListener(({ tabId }) => {
  if (controlledTabs.has(tabId)) {
    const st = controlledTabs.get(tabId);
    pushBadgeToTab(tabId, st.statusText || "Controlled by Agent", Boolean(st.working));
  }
});

chrome.tabs.onUpdated.addListener((tabId, changeInfo) => {
  if (changeInfo.status === "complete" && controlledTabs.has(tabId)) {
    const st = controlledTabs.get(tabId);
    pushBadgeToTab(tabId, st.statusText || "Controlled by Agent", Boolean(st.working));
  }
});

chrome.tabs.onRemoved.addListener((tabId) => {
  controlledTabs.delete(tabId);
  if (activeAgentTabId === tabId) activeAgentTabId = null;
  broadcastPopupState();
});

chrome.runtime.onMessage.addListener((msg, sender, sendResponse) => {
  if (!msg || typeof msg !== "object") return false;
  if (msg.type === "elora_query_tab_badge") {
    const tabId = sender && sender.tab ? sender.tab.id : null;
    if (tabId && controlledTabs.has(tabId)) {
      sendResponse(controlledTabs.get(tabId));
    } else {
      sendResponse({ active: false });
    }
    return true;
  }
  if (msg.type === "elora_popup_get_state") {
    sendResponse({
      connectionState,
      controlledCount: controlledTabs.size,
      activeAgentTabId,
    });
    return true;
  }
  if (msg.type === "elora_popup_reconnect") {
    backoffMs = 1000;
    if (ws) {
      try {
        ws.close();
      } catch (_e) {}
    }
    connectWs();
    sendResponse({ ok: true });
    return true;
  }
  if (msg.type === "elora_popup_release") {
    releaseAllTabs().then((res) => sendResponse(res));
    return true;
  }
  return false;
});

async function pushBadgeToTab(tabId, statusText = "Active", working = false) {
  if (!tabId) return;
  const state = {
    active: true,
    statusText,
    working: Boolean(working),
    groupTitle: GROUP_TITLE,
  };
  controlledTabs.set(tabId, state);
  broadcastPopupState();
  try {
    await chrome.tabs.sendMessage(tabId, { type: "elora_badge", state });
  } catch (_err) {
    try {
      await chrome.scripting.executeScript({
        target: { tabId },
        files: ["content_overlay.js"],
      });
      await chrome.tabs.sendMessage(tabId, { type: "elora_badge", state });
    } catch (_e2) {}
  }
}

async function ensureTabInAgentGroup(tabId, windowId) {
  if (!tabId) return null;
  try {
    const tab = await chrome.tabs.get(tabId);
    const winId = windowId || tab.windowId;
    if (tab.groupId && tab.groupId !== -1) {
      try {
        const g = await chrome.tabGroups.get(tab.groupId);
        if (g && g.title === GROUP_TITLE) {
          return tab.groupId;
        }
      } catch (_e) {}
    }
    let existingGroupId = null;
    try {
      const groups = await chrome.tabGroups.query({ windowId: winId, title: GROUP_TITLE });
      if (groups && groups.length > 0) {
        existingGroupId = groups[0].id;
      }
    } catch (_e) {}

    if (existingGroupId !== null) {
      await chrome.tabs.group({ groupId: existingGroupId, tabIds: [tabId] });
      return existingGroupId;
    }
    const newGroupId = await chrome.tabs.group({
      tabIds: [tabId],
      createProperties: { windowId: winId },
    });
    await chrome.tabGroups.update(newGroupId, {
      title: GROUP_TITLE,
      color: GROUP_COLOR,
      collapsed: false,
    });
    return newGroupId;
  } catch (_err) {
    return null;
  }
}

async function releaseAllTabs() {
  const ids = Array.from(controlledTabs.keys());
  for (const tid of ids) {
    try {
      await chrome.tabs.sendMessage(tid, { type: "elora_badge", state: { active: false } });
    } catch (_e) {}
    try {
      await chrome.tabs.ungroup(tid);
    } catch (_e) {}
  }
  controlledTabs.clear();
  activeAgentTabId = null;
  broadcastPopupState();
  return { ok: true, released: ids.length };
}

function parseUrlParts(rawUrl) {
  const raw = String(rawUrl || "").trim();
  if (!raw) return { norm: "", host: "", path: "" };
  const cand = /^(https?|chrome|edge):\/\//i.test(raw) ? raw : `https://${raw}`;
  try {
    const u = new URL(cand);
    let host = u.hostname.toLowerCase();
    if (host.startsWith("www.")) host = host.slice(4);
    else if (host.startsWith("m.")) host = host.slice(2);
    const path = u.pathname.replace(/\/+$/, "");
    return { norm: `${host}${path}${u.search || ""}`, host, path };
  } catch (_e) {
    return { norm: raw.toLowerCase(), host: raw.toLowerCase(), path: "" };
  }
}

function tabMatchesUrl(targetUrl, tab) {
  const t = parseUrlParts(targetUrl);
  const a = parseUrlParts(tab.url || "");
  if (!t.host || !a.host) return false;
  if (a.norm === t.norm) return true;
  if (a.host === t.host && !t.path) return true;
  if (t.path && a.norm.startsWith(t.norm)) return true;
  return false;
}

function matchTabByQuery(query, tabs) {
  const q = String(query || "").trim();
  if (!q || !tabs.length) return null;
  if (/^\d+$/.test(q)) {
    const byId = tabs.find((t) => t.id === Number(q));
    if (byId) return byId;
    const idx = Number(q) - 1;
    if (idx >= 0 && idx < tabs.length) return tabs[idx];
  }
  const ql = q.toLowerCase();
  const byUrl = tabs.find((t) => (t.url || "").toLowerCase().includes(ql));
  if (byUrl) return byUrl;
  const byTitle = tabs.find((t) => (t.title || "").toLowerCase().includes(ql));
  if (byTitle) return byTitle;

  const filler = new Set(["tab", "page", "chrome", "google", "the", "open", "creator", "app", "website", "site"]);
  const tokens = (ql.match(/[a-z0-9]+/g) || []).filter((tok) => tok.length >= 3 && !filler.has(tok));
  if (tokens.length) {
    let best = null;
    let bestScore = 0;
    for (const t of tabs) {
      const hay = `${t.title || ""} ${t.url || ""}`.toLowerCase();
      const hits = tokens.filter((tok) => hay.includes(tok)).length;
      if (hits === tokens.length || (tokens.length >= 2 && hits >= 2)) {
        const sc = hits / tokens.length;
        if (sc > bestScore) {
          bestScore = sc;
          best = t;
        }
      }
    }
    if (best) return best;
  }
  return null;
}

async function resolveTargetTab(explicitTabId) {
  if (explicitTabId) {
    try {
      const t = await chrome.tabs.get(Number(explicitTabId));
      if (t) return t;
    } catch (_e) {}
  }
  if (activeAgentTabId) {
    try {
      const t = await chrome.tabs.get(Number(activeAgentTabId));
      if (t) return t;
    } catch (_e) {}
  }
  const activeTabs = await chrome.tabs.query({ active: true, lastFocusedWindow: true });
  if (activeTabs && activeTabs.length) return activeTabs[0];
  const anyTabs = await chrome.tabs.query({});
  return anyTabs && anyTabs.length ? anyTabs[0] : null;
}

function waitForTabComplete(tabId, timeoutMs = 8000) {
  return new Promise((resolve) => {
    let done = false;
    const finish = () => {
      if (done) return;
      done = true;
      chrome.tabs.onUpdated.removeListener(listener);
      clearTimeout(timer);
      resolve();
    };
    const listener = (id, info) => {
      if (id === tabId && info.status === "complete") {
        setTimeout(finish, 250);
      }
    };
    const timer = setTimeout(finish, timeoutMs);
    chrome.tabs.onUpdated.addListener(listener);
    chrome.tabs.get(tabId, (tab) => {
      if (chrome.runtime.lastError || !tab || tab.status === "complete") {
        setTimeout(finish, 180);
      }
    });
  });
}

function formatTabSummary(tabs) {
  return tabs.map((t, i) => ({
    index: i + 1,
    tabId: t.id,
    windowId: t.windowId,
    title: t.title || "",
    url: t.url || "",
    active: Boolean(t.active),
    groupId: t.groupId ?? -1,
    controlled: controlledTabs.has(t.id),
  }));
}

async function runDomSnapshot(tabId, interactive = true) {
  const [{ result }] = await chrome.scripting.executeScript({
    target: { tabId },
    func: (wantInteractive) => {
      const isVisible = (el) => {
        if (!el || el.disabled) return false;
        const style = window.getComputedStyle(el);
        if (!style || style.display === "none" || style.visibility === "hidden" || parseFloat(style.opacity || "1") === 0) {
          return false;
        }
        const rect = el.getBoundingClientRect();
        return rect.width > 1 && rect.height > 1;
      };
      const refs = {};
      const lines = [];
      if (wantInteractive) {
        const sel = [
          "a[href]",
          "button",
          "input",
          "textarea",
          "select",
          "[role='button']",
          "[role='link']",
          "[role='textbox']",
          "[role='tab']",
          "[contenteditable='true']",
          "[contenteditable='']",
        ].join(",");
        const nodes = Array.from(document.querySelectorAll(sel));
        let idx = 0;
        for (const el of nodes) {
          if (!isVisible(el)) continue;
          if (el.closest("#elora-agent-control-host")) continue;
          idx += 1;
          if (idx > 140) break;
          const refKey = `e${idx}`;
          el.setAttribute("data-elora-ref", refKey);
          const tag = el.tagName.toLowerCase();
          const role = el.getAttribute("role") || tag;
          const aria = (el.getAttribute("aria-label") || "").trim();
          const ph = (el.getAttribute("placeholder") || "").trim();
          const titleAttr = (el.getAttribute("title") || "").trim();
          const txt = (el.innerText || el.value || "").replace(/\s+/g, " ").trim().slice(0, 90);
          const label = aria || ph || titleAttr || txt || (el.getAttribute("name") || "");
          refs[`@${refKey}`] = { role, label: label.slice(0, 90), tag };
          lines.push(`[@${refKey}] <${role}> ${label.slice(0, 100)}`);
        }
      }
      const bodyClone = document.body ? document.body.innerText : "";
      return {
        ok: true,
        url: location.href,
        title: document.title,
        elementCount: Object.keys(refs).length,
        refs,
        snapshot: lines.join("\n").slice(0, 6000),
        text: String(bodyClone || "").trim().slice(0, 6000),
      };
    },
    args: [Boolean(interactive)],
  });
  return result || { ok: false, error: "Empty snapshot result" };
}

async function handleCommand(command, args) {
  switch (command) {
    case "ping":
    case "list_tabs": {
      const tabs = await chrome.tabs.query({});
      const active = tabs.find((t) => t.active) || null;
      return {
        ok: true,
        provider: "chrome-extension",
        activeTabId: active ? active.id : null,
        activeAgentTabId,
        activeUrl: active ? active.url || "" : "",
        activeTitle: active ? active.title || "" : "",
        tabs: formatTabSummary(tabs),
      };
    }

    case "open_url": {
      let target = String(args.url || "").trim();
      if (!target) return { ok: false, error: "URL is required." };
      if (!/^(https?|chrome|edge):\/\//i.test(target)) {
        target = "https://" + target;
      }
      const newTab = Boolean(args.newTab);
      const background = Boolean(args.background);
      const allTabs = await chrome.tabs.query({});
      let tab = null;
      let reused = false;
      if (!newTab) {
        tab = allTabs.find((t) => tabMatchesUrl(target, t)) || null;
      }
      if (tab) {
        reused = true;
        if (!background) {
          await chrome.tabs.update(tab.id, { active: true });
        }
      } else {
        tab = await chrome.tabs.create({ url: target, active: !background });
      }
      activeAgentTabId = tab.id;
      await ensureTabInAgentGroup(tab.id, tab.windowId);
      await pushBadgeToTab(tab.id, background ? "Working in background..." : "Opening page...", true);
      await waitForTabComplete(tab.id, reused ? 1200 : 8000);
      const freshTab = await chrome.tabs.get(tab.id);
      let snap = { snapshot: "", refs: {}, title: freshTab.title || "", url: freshTab.url || target };
      try {
        snap = await runDomSnapshot(tab.id, true);
      } catch (_e) {}
      await pushBadgeToTab(tab.id, background ? "Background tab ready" : "Controlled by Agent", false);
      const updatedTabs = await chrome.tabs.query({});
      return {
        ok: true,
        provider: "chrome-extension",
        tabId: tab.id,
        reusedExistingTab: reused,
        background,
        grouped: GROUP_TITLE,
        url: snap.url || freshTab.url || target,
        title: snap.title || freshTab.title || "",
        snapshot: snap.snapshot || "",
        refs: snap.refs || {},
        tabs: formatTabSummary(updatedTabs),
      };
    }

    case "switch_tab":
    case "tabs": {
      const action = command === "switch_tab" ? "switch" : String(args.action || "list").toLowerCase();
      const val = String(args.value || args.query || "").trim();
      if (action === "list") {
        const tabs = await chrome.tabs.query({});
        const active = tabs.find((t) => t.active) || null;
        return {
          ok: true,
          provider: "chrome-extension",
          activeTabId: active ? active.id : null,
          activeUrl: active ? active.url || "" : "",
          activeTitle: active ? active.title || "" : "",
          tabs: formatTabSummary(tabs),
        };
      }
      if (action === "new") {
        if (val) return handleCommand("open_url", { url: val, newTab: true, background: Boolean(args.background) });
        const t = await chrome.tabs.create({ active: !args.background });
        activeAgentTabId = t.id;
        await ensureTabInAgentGroup(t.id, t.windowId);
        await pushBadgeToTab(t.id, "Controlled by Agent", false);
        return { ok: true, provider: "chrome-extension", tabId: t.id, grouped: GROUP_TITLE };
      }
      if (action === "close") {
        const target = await resolveTargetTab(args.tabId);
        if (!target) return { ok: false, error: "No tab to close." };
        await chrome.tabs.remove(target.id);
        controlledTabs.delete(target.id);
        if (activeAgentTabId === target.id) activeAgentTabId = null;
        return { ok: true, provider: "chrome-extension", closedTabId: target.id };
      }
      if (action === "release") {
        return await releaseAllTabs();
      }
      if (action === "switch" || action === "select") {
        const tabs = await chrome.tabs.query({});
        const match = args.tabId ? tabs.find((t) => t.id === Number(args.tabId)) : matchTabByQuery(val, tabs);
        if (!match) {
          return {
            ok: false,
            error: `No open Chrome tab matches '${val || args.tabId}'.`,
            tabs: formatTabSummary(tabs),
          };
        }
        const background = Boolean(args.background);
        if (!background) {
          await chrome.tabs.update(match.id, { active: true });
        }
        activeAgentTabId = match.id;
        await ensureTabInAgentGroup(match.id, match.windowId);
        await pushBadgeToTab(match.id, background ? "Working in background..." : "Controlled by Agent", false);
        let snap = {};
        try {
          snap = await runDomSnapshot(match.id, true);
        } catch (_e) {}
        return {
          ok: true,
          switched: !background,
          provider: "chrome-extension",
          tabId: match.id,
          title: match.title || "",
          url: match.url || "",
          grouped: GROUP_TITLE,
          snapshot: snap.snapshot || "",
          refs: snap.refs || {},
        };
      }
      return { ok: false, error: `Unsupported tab action: ${action}` };
    }

    case "snapshot": {
      const tab = await resolveTargetTab(args.tabId);
      if (!tab) return { ok: false, error: "No Chrome tab available." };
      activeAgentTabId = tab.id;
      await ensureTabInAgentGroup(tab.id, tab.windowId);
      await pushBadgeToTab(tab.id, tab.active ? "Inspecting page..." : "Inspecting in background...", true);
      const snap = await runDomSnapshot(tab.id, args.interactive !== false);
      await pushBadgeToTab(tab.id, tab.active ? "Controlled by Agent" : "Background tab controlled", false);
      return {
        ...snap,
        provider: "chrome-extension",
        tabId: tab.id,
        background: !tab.active,
        grouped: GROUP_TITLE,
      };
    }

    case "get_text": {
      const tab = await resolveTargetTab(args.tabId);
      if (!tab) return { ok: false, error: "No Chrome tab available." };
      activeAgentTabId = tab.id;
      await ensureTabInAgentGroup(tab.id, tab.windowId);
      await pushBadgeToTab(tab.id, tab.active ? "Reading page..." : "Reading in background...", true);
      const targetSel = String(args.target || "body").trim() || "body";
      const [{ result }] = await chrome.scripting.executeScript({
        target: { tabId: tab.id },
        func: (sel) => {
          let el = document.body;
          if (sel && sel.toLowerCase() !== "body") {
            const ref = sel.startsWith("@") ? sel.slice(1) : sel;
            if (/^e\d+$/i.test(ref)) {
              el = document.querySelector(`[data-elora-ref='${ref.toLowerCase()}']`) || el;
            } else {
              try {
                el = document.querySelector(sel) || el;
              } catch (_e) {}
            }
          }
          return {
            ok: true,
            url: location.href,
            title: document.title,
            text: String(el ? el.innerText || el.textContent || "" : "").trim().slice(0, 12000),
          };
        },
        args: [targetSel],
      });
      await pushBadgeToTab(tab.id, tab.active ? "Controlled by Agent" : "Background tab controlled", false);
      return {
        ...(result || { ok: false, error: "Could not read tab text" }),
        provider: "chrome-extension",
        tabId: tab.id,
        background: !tab.active,
      };
    }

    case "click": {
      const tab = await resolveTargetTab(args.tabId);
      if (!tab) return { ok: false, error: "No Chrome tab available." };
      const target = String(args.target || "").trim();
      if (!target) return { ok: false, error: "Target is required." };
      activeAgentTabId = tab.id;
      await ensureTabInAgentGroup(tab.id, tab.windowId);
      await pushBadgeToTab(tab.id, `Clicking: ${target.slice(0, 26)}`, true);

      const [{ result }] = await chrome.scripting.executeScript({
        target: { tabId: tab.id },
        func: (rawTarget) => {
          const isVisible = (el) => {
            if (!el) return false;
            const st = window.getComputedStyle(el);
            if (!st || st.display === "none" || st.visibility === "hidden") return false;
            const r = el.getBoundingClientRect();
            return r.width > 0 && r.height > 0;
          };
          let el = null;
          const ref = rawTarget.startsWith("@") ? rawTarget.slice(1) : rawTarget;
          if (/^e\d+$/i.test(ref)) {
            el = document.querySelector(`[data-elora-ref='${ref.toLowerCase()}']`);
          }
          if (!el) {
            try {
              el = document.querySelector(rawTarget);
            } catch (_e) {}
          }
          if (!el) {
            const ql = rawTarget.toLowerCase();
            const cands = Array.from(
              document.querySelectorAll("button, a, [role='button'], [role='link'], [role='tab'], input[type='submit'], input[type='button'], [contenteditable='true']")
            ).filter((n) => isVisible(n) && !n.closest("#elora-agent-control-host"));
            el =
              cands.find((n) => {
                const label = `${n.getAttribute("aria-label") || ""} ${n.getAttribute("title") || ""} ${n.innerText || n.value || ""}`
                  .replace(/\s+/g, " ")
                  .trim()
                  .toLowerCase();
                return label === ql;
              }) ||
              cands.find((n) => {
                const label = `${n.getAttribute("aria-label") || ""} ${n.getAttribute("title") || ""} ${n.innerText || n.value || ""}`
                  .replace(/\s+/g, " ")
                  .trim()
                  .toLowerCase();
                return label.includes(ql);
              });
          }
          if (!el) {
            return { ok: false, verified: false, error: `Element '${rawTarget}' not found in DOM.` };
          }
          el.scrollIntoView({ behavior: "instant", block: "center", inline: "center" });
          if (typeof el.focus === "function") el.focus();
          for (const evType of ["pointerdown", "mousedown", "pointerup", "mouseup"]) {
            el.dispatchEvent(new MouseEvent(evType, { bubbles: true, cancelable: true, view: window }));
          }
          el.click();
          const label = (el.getAttribute("aria-label") || el.innerText || el.value || rawTarget).trim().slice(0, 80);
          return { ok: true, verified: true, clicked: rawTarget, label };
        },
        args: [target],
      });

      await new Promise((r) => setTimeout(r, 300));
      let snap = {};
      if (result && result.ok) {
        try {
          snap = await runDomSnapshot(tab.id, true);
        } catch (_e) {}
      }
      await pushBadgeToTab(tab.id, tab.active ? "Controlled by Agent" : "Background tab controlled", false);
      return {
        ...(result || { ok: false, error: "Click failed" }),
        provider: "chrome-extension",
        tabId: tab.id,
        background: !tab.active,
        snapshot: snap.snapshot || "",
        refs: snap.refs || {},
      };
    }

    case "fill": {
      const tab = await resolveTargetTab(args.tabId);
      if (!tab) return { ok: false, error: "No Chrome tab available." };
      const target = String(args.target || "").trim();
      const text = String(args.text || "");
      const submit = Boolean(args.submit);
      if (!target) return { ok: false, error: "Target input is required." };
      activeAgentTabId = tab.id;
      await ensureTabInAgentGroup(tab.id, tab.windowId);
      await pushBadgeToTab(tab.id, `Filling: ${target.slice(0, 26)}`, true);

      const [{ result }] = await chrome.scripting.executeScript({
        target: { tabId: tab.id },
        func: (rawTarget, valueToSet, doSubmit) => {
          const isVisible = (el) => {
            if (!el) return false;
            const st = window.getComputedStyle(el);
            if (!st || st.display === "none" || st.visibility === "hidden") return false;
            const r = el.getBoundingClientRect();
            return r.width > 0 && r.height > 0;
          };
          let el = null;
          const ref = rawTarget.startsWith("@") ? rawTarget.slice(1) : rawTarget;
          if (/^e\d+$/i.test(ref)) {
            el = document.querySelector(`[data-elora-ref='${ref.toLowerCase()}']`);
          }
          if (!el) {
            try {
              el = document.querySelector(rawTarget);
            } catch (_e) {}
          }
          if (!el) {
            const ql = rawTarget.toLowerCase();
            const inputs = Array.from(
              document.querySelectorAll("input, textarea, [contenteditable='true'], [contenteditable=''], [role='textbox']")
            ).filter((n) => isVisible(n) && !n.closest("#elora-agent-control-host"));
            el =
              inputs.find((n) => {
                const hay = [
                  n.getAttribute("aria-label"),
                  n.getAttribute("placeholder"),
                  n.getAttribute("name"),
                  n.getAttribute("title"),
                  n.id,
                ]
                  .filter(Boolean)
                  .join(" ")
                  .toLowerCase();
                return hay.includes(ql);
              }) || null;
          }
          if (!el) {
            return {
              ok: false,
              verified: false,
              doNotClaimDone: true,
              error: `Input element '${rawTarget}' not found in DOM.`,
            };
          }
          el.scrollIntoView({ behavior: "instant", block: "center" });
          el.focus();

          if (el.isContentEditable) {
            try {
              const sel = window.getSelection();
              const range = document.createRange();
              range.selectNodeContents(el);
              sel.removeAllRanges();
              sel.addRange(range);
              document.execCommand("insertText", false, valueToSet);
            } catch (_e) {
              el.textContent = valueToSet;
            }
            if ((el.innerText || "").trim() !== valueToSet.trim()) {
              el.textContent = valueToSet;
            }
            el.dispatchEvent(new InputEvent("input", { bubbles: true, data: valueToSet, inputType: "insertText" }));
            el.dispatchEvent(new Event("change", { bubbles: true }));
          } else {
            const proto = el.tagName === "TEXTAREA" ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
            const desc = Object.getOwnPropertyDescriptor(proto, "value");
            if (desc && desc.set) {
              desc.set.call(el, valueToSet);
            } else {
              el.value = valueToSet;
            }
            el.dispatchEvent(new Event("input", { bubbles: true }));
            el.dispatchEvent(new Event("change", { bubbles: true }));
          }

          if (doSubmit) {
            el.dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", code: "Enter", keyCode: 13, bubbles: true }));
            el.dispatchEvent(new KeyboardEvent("keyup", { key: "Enter", code: "Enter", keyCode: 13, bubbles: true }));
            if (el.form && typeof el.form.requestSubmit === "function") {
              try {
                el.form.requestSubmit();
              } catch (_e) {}
            }
          }

          const readBack = String(el.isContentEditable ? el.innerText || el.textContent || "" : el.value || "").trim();
          const wantSnippet = valueToSet.trim().slice(0, 20);
          const matched = !wantSnippet || readBack.includes(wantSnippet);
          return {
            ok: true,
            verified: matched,
            doNotClaimDone: !matched,
            filled: rawTarget,
            readBack: readBack.slice(0, 200),
            submitted: doSubmit,
          };
        },
        args: [target, text, submit],
      });

      await pushBadgeToTab(tab.id, tab.active ? "Controlled by Agent" : "Background tab controlled", false);
      return {
        ...(result || { ok: false, error: "Fill failed" }),
        provider: "chrome-extension",
        tabId: tab.id,
        background: !tab.active,
      };
    }

    case "scroll": {
      const tab = await resolveTargetTab(args.tabId);
      if (!tab) return { ok: false, error: "No Chrome tab available." };
      const direction = String(args.direction || "down").toLowerCase();
      const px = Math.max(120, Math.min(5000, Number(args.pixels) || 700));
      activeAgentTabId = tab.id;
      await ensureTabInAgentGroup(tab.id, tab.windowId);
      await pushBadgeToTab(tab.id, `Scrolling ${direction}...`, true);

      const [{ result }] = await chrome.scripting.executeScript({
        target: { tabId: tab.id },
        func: (dir, dist) => {
          const dx = dir === "left" ? -dist : dir === "right" ? dist : 0;
          const dy = dir === "up" ? -dist : dir === "down" ? dist : 0;
          const beforeY = window.scrollY;
          window.scrollBy({ left: dx, top: dy, behavior: "instant" });
          let moved = Math.abs(window.scrollY - beforeY) > 2;
          // If document body didn't scroll, find the largest scrollable inner container (common in YT Studio/SPAs)
          if (!moved && dy !== 0) {
            const containers = Array.from(document.querySelectorAll("div, main, section, ytcp-app")).filter((el) => {
              const st = window.getComputedStyle(el);
              return (st.overflowY === "auto" || st.overflowY === "scroll") && el.scrollHeight > el.clientHeight + 20;
            });
            containers.sort((a, b) => b.clientHeight - a.clientHeight);
            if (containers.length > 0) {
              const target = containers[0];
              const bTop = target.scrollTop;
              target.scrollTop += dy;
              moved = Math.abs(target.scrollTop - bTop) > 2;
            }
          }
          return {
            ok: true,
            verified: moved || window.scrollY > 0,
            scrollY: Math.round(window.scrollY),
            scrollHeight: document.documentElement.scrollHeight,
            direction: dir,
          };
        },
        args: [direction, px],
      });

      await pushBadgeToTab(tab.id, tab.active ? "Controlled by Agent" : "Background tab controlled", false);
      return {
        ...(result || { ok: false, error: "Scroll failed" }),
        provider: "chrome-extension",
        tabId: tab.id,
        background: !tab.active,
      };
    }

    case "press": {
      const tab = await resolveTargetTab(args.tabId);
      if (!tab) return { ok: false, error: "No Chrome tab available." };
      const key = String(args.key || "").trim();
      if (!key) return { ok: false, error: "Key is required." };
      activeAgentTabId = tab.id;
      const [{ result }] = await chrome.scripting.executeScript({
        target: { tabId: tab.id },
        func: (k) => {
          const el = document.activeElement || document.body;
          el.dispatchEvent(new KeyboardEvent("keydown", { key: k, bubbles: true }));
          el.dispatchEvent(new KeyboardEvent("keyup", { key: k, bubbles: true }));
          return { ok: true, key: k, targetTag: el.tagName };
        },
        args: [key],
      });
      return { ...(result || { ok: true }), provider: "chrome-extension", tabId: tab.id };
    }

    case "wait": {
      const arg = String(args.targetOrMs || "2000").trim();
      const ms = /^\d+$/.test(arg) ? Math.min(10000, Math.max(200, Number(arg))) : 1800;
      await new Promise((r) => setTimeout(r, ms));
      const tab = await resolveTargetTab(args.tabId);
      if (!tab) return { ok: true, waited: ms, provider: "chrome-extension" };
      const snap = await runDomSnapshot(tab.id, true);
      return {
        ...snap,
        waited: ms,
        provider: "chrome-extension",
        tabId: tab.id,
        background: !tab.active,
      };
    }

    default:
      return { ok: false, error: `Unknown extension command: ${command}` };
  }
}

connectWs();
