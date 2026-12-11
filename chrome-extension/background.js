const DEFAULT_WS_PORT = 8766;
const GROUP_TITLE = "Rose Agent";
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
      type: "rose_popup_state",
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

chrome.alarms.create("roseKeepAlive", { periodInMinutes: 0.4 });
chrome.alarms.onAlarm.addListener((alarm) => {
  if (alarm.name === "roseKeepAlive") {
    connectWs();
  }
});

chrome.runtime.onInstalled.addListener(() => {
  connectWs();
});

chrome.runtime.onStartup.addListener(() => {
  connectWs();
});

// Show "Controlled by Rose Agent" badge immediately whenever user switches onto an agent-controlled tab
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
  if (msg.type === "rose_query_tab_badge") {
    const tabId = sender && sender.tab ? sender.tab.id : null;
    if (tabId && controlledTabs.has(tabId)) {
      sendResponse(controlledTabs.get(tabId));
    } else {
      sendResponse({ active: false });
    }
    return true;
  }
  if (msg.type === "rose_popup_get_state") {
    sendResponse({
      connectionState,
      controlledCount: controlledTabs.size,
      activeAgentTabId,
    });
    return true;
  }
  if (msg.type === "rose_popup_reconnect") {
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
  if (msg.type === "rose_popup_release") {
    releaseAllTabs().then((res) => sendResponse(res));
    return true;
  }
  if (msg.type === "rose_vault_save_candidate") {
    // Detected sign-in from a content script. Forward ONLY to the local
    // Rose backend; never log the payload. Saving still needs the user
    // to click Save in the dashboard popup.
    forwardVaultSaveCandidate(msg);
    sendResponse({ ok: true });
    return true;
  }
  return false;
});

// origin + username -> timestamp; one prompt per login per 30s even if
// several tabs/frames report the same submission.
const vaultCandidateRecent = new Map();
let vaultBadgeTimer = null;

function forwardVaultSaveCandidate(msg) {
  const siteUrl = String(msg.siteUrl || "");
  const username = String(msg.username || "");
  if (!siteUrl || !msg.password) return;
  let origin = siteUrl;
  try {
    origin = new URL(siteUrl).origin;
  } catch (_e) {}
  const key = `${origin}|${username.toLowerCase()}`;
  const now = Date.now();
  if (now - (vaultCandidateRecent.get(key) || 0) < 30000) return;
  vaultCandidateRecent.set(key, now);
  fetch("http://127.0.0.1:8765/api/vault/save-prompt", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ siteUrl, username, password: msg.password }),
  })
    .then((resp) => resp.json())
    .then((data) => {
      if (data && data.prompted) {
        // Dashboard popup is the real prompt; the badge just hints that
        // one is waiting if the dashboard tab is closed. It carries no
        // site or account information and clears when the prompt expires.
        try {
          chrome.action.setBadgeText({ text: "1" });
          chrome.action.setBadgeBackgroundColor({ color: "#b91c1c" });
        } catch (_e) {}
        if (vaultBadgeTimer) clearTimeout(vaultBadgeTimer);
        vaultBadgeTimer = setTimeout(() => {
          try {
            chrome.action.setBadgeText({ text: "" });
          } catch (_e) {}
        }, 120000);
      }
    })
    .catch(() => {
      // Backend offline: drop silently, never retry with credentials.
    });
}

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
    await chrome.tabs.sendMessage(tabId, { type: "rose_badge", state });
  } catch (_err) {
    try {
      await chrome.scripting.executeScript({
        target: { tabId },
        files: ["content_overlay.js"],
      });
      await chrome.tabs.sendMessage(tabId, { type: "rose_badge", state });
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
      await chrome.tabs.sendMessage(tid, { type: "rose_badge", state: { active: false } });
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

async function injectTargeting(tabId) {
  try {
    await chrome.scripting.executeScript({ target: { tabId }, files: ["targeting.js"] });
    return true;
  } catch (_e) {
    return false;
  }
}

async function runDomSnapshot(tabId, interactive = true) {
  await injectTargeting(tabId);
  const [{ result }] = await chrome.scripting.executeScript({
    target: { tabId },
    func: (wantInteractive) => {
      const T = window.__roseTargeting;
      const refs = {};
      const lines = [];
      if (wantInteractive && T) {
        const items = T.collectElements(document, window)
          .filter((it) => it.desc.visible && it.desc.enabled)
          .slice(0, 140);
        const stored = {};
        items.forEach((it, i) => {
          const refKey = `e${i + 1}`;
          it.el.setAttribute("data-rose-ref", refKey);
          it.el.setAttribute("data-rose-fp", it.desc.fingerprint);
          stored[refKey] = {
            fingerprint: it.desc.fingerprint,
            label: it.desc.label,
            role: it.desc.role,
            tag: it.desc.tag,
          };
          refs[`@${refKey}`] = {
            role: it.desc.role,
            label: it.desc.label.slice(0, 90),
            tag: it.desc.tag,
            fingerprint: it.desc.fingerprint,
            inViewport: it.desc.inViewport,
            frame: it.desc.frame || undefined,
          };
          lines.push(`[@${refKey}] <${it.desc.role}> ${it.desc.label.slice(0, 100)}`);
        });
        window.__roseRefs = stored;
      }
      return {
        ok: true,
        url: location.href,
        title: document.title,
        elementCount: Object.keys(refs).length,
        refs,
        snapshot: lines.join("\n").slice(0, 6000),
        text: String(document.body ? document.body.innerText || "" : "").trim().slice(0, 6000),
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
              el = document.querySelector(`[data-rose-ref='${ref.toLowerCase()}']`) || el;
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
      await injectTargeting(tab.id);

      const [{ result }] = await chrome.scripting.executeScript({
        target: { tabId: tab.id },
        func: async (rawTarget) => {
          const T = window.__roseTargeting;
          if (!T) return { ok: false, verified: false, doNotClaimDone: true, error: "Targeting engine failed to inject." };
          const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
          const items = T.collectElements(document, window);
          const byDesc = new Map(items.map((it) => [it.desc, it.el]));
          const describeCands = (cands) =>
            cands.map((c) => ({
              label: c.desc.label.slice(0, 80),
              role: c.desc.role,
              tag: c.desc.tag,
              score: c.score,
              inViewport: c.desc.inViewport,
              frame: c.desc.frame || undefined,
            }));

          let el = null;
          let resolvedVia = "";
          let nextCandidate = null;
          const ref = rawTarget.startsWith("@") ? rawTarget.slice(1) : rawTarget;
          if (/^e\d+$/i.test(ref)) {
            const stored = (window.__roseRefs || {})[ref.toLowerCase()];
            const found = document.querySelector(`[data-rose-ref='${ref.toLowerCase()}']`);
            if (found && stored) {
              const nowDesc = T.describeElement(found, window, "");
              if (nowDesc.fingerprint === stored.fingerprint) {
                el = found;
                resolvedVia = "ref";
              } else {
                // Stale ref: a different element now sits at this ref.
                // Re-resolve by the stored label instead of clicking blind.
                const re = T.resolveTarget(stored.label, items.map((i) => i.desc));
                if (re.status === "ok") {
                  el = byDesc.get(re.best.desc);
                  resolvedVia = "stale-ref-reresolved";
                } else {
                  return {
                    ok: false, verified: false, doNotClaimDone: true, staleRef: true,
                    error: `Ref '${rawTarget}' is stale (page changed since snapshot) and '${stored.label}' could not be uniquely re-found. Take a fresh browser_snapshot.`,
                    candidates: describeCands(re.candidates),
                  };
                }
              }
            } else if (found && !stored) {
              el = found;
              resolvedVia = "ref-unverified";
            } else if (stored) {
              const re = T.resolveTarget(stored.label, items.map((i) => i.desc));
              if (re.status === "ok") {
                el = byDesc.get(re.best.desc);
                resolvedVia = "ref-gone-reresolved";
              }
            }
            if (!el) {
              return {
                ok: false, verified: false, doNotClaimDone: true, staleRef: true,
                error: `Ref '${rawTarget}' not found. Take a fresh browser_snapshot.`,
              };
            }
          }
          if (!el && /^[#.\[>:]/.test(rawTarget)) {
            try { el = document.querySelector(rawTarget); } catch (_e) {}
            if (el) resolvedVia = "selector";
          }
          if (!el) {
            const res = T.resolveTarget(rawTarget, items.map((i) => i.desc));
            if (res.status === "ambiguous") {
              return {
                ok: false, verified: false, doNotClaimDone: true, ambiguous: true,
                error: `'${rawTarget}' matches multiple elements equally. Take browser_snapshot and click the exact @ref.`,
                candidates: describeCands(res.candidates),
              };
            }
            if (res.status !== "ok") {
              return {
                ok: false, verified: false, doNotClaimDone: true,
                error: `Element '${rawTarget}' not found in DOM.`,
                candidates: describeCands(res.candidates),
              };
            }
            el = byDesc.get(res.best.desc);
            resolvedVia = "scored-label";
            if (res.candidates.length > 1 && res.candidates[1].score >= 40) {
              nextCandidate = byDesc.get(res.candidates[1].desc);
            }
          }
          const desc = T.describeElement(el, window, "");
          if (!desc.visible || !desc.enabled) {
            return {
              ok: false, verified: false, doNotClaimDone: true,
              error: `'${desc.label || rawTarget}' is ${!desc.visible ? "hidden" : "disabled"}; not clicking it.`,
            };
          }
          const before = T.pageState(document, window);
          const at = T.clickElement(el, window);
          await sleep(350);
          let after = T.pageState(document, window);
          let check = T.verifyChange(before, after);
          let retried = false;
          if (!check.changed && nextCandidate && nextCandidate !== el && nextCandidate.isConnected) {
            // One smart retry with the next-best candidate.
            retried = true;
            const before2 = T.pageState(document, window);
            T.clickElement(nextCandidate, window);
            await sleep(350);
            after = T.pageState(document, window);
            check = T.verifyChange(before2, after);
            el = nextCandidate;
          }
          const finalDesc = T.describeElement(el, window, "");
          return {
            ok: true,
            verified: check.changed,
            doNotClaimDone: !check.changed,
            clicked: rawTarget,
            label: (finalDesc.label || rawTarget).slice(0, 80),
            resolvedVia,
            retriedWithNextCandidate: retried,
            clickAt: at,
            changeSignals: check.signals,
            note: check.changed
              ? undefined
              : "Click dispatched but no URL/title/focus/DOM change was observed; verify with browser_snapshot before claiming done.",
          };
        },
        args: [target],
      });

      await new Promise((r) => setTimeout(r, 200));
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

    case "drag": {
      const tab = await resolveTargetTab(args.tabId);
      if (!tab) return { ok: false, error: "No Chrome tab available." };
      const target = String(args.target || "").trim();
      if (!target) return { ok: false, error: "Target is required." };
      activeAgentTabId = tab.id;
      await ensureTabInAgentGroup(tab.id, tab.windowId);
      await pushBadgeToTab(tab.id, `Dragging: ${target.slice(0, 26)}`, true);
      await injectTargeting(tab.id);
      const [{ result }] = await chrome.scripting.executeScript({
        target: { tabId: tab.id },
        func: async (rawTarget, toTarget, dx, dy, value) => {
          const T = window.__roseTargeting;
          if (!T) return { ok: false, verified: false, doNotClaimDone: true, error: "Targeting engine failed to inject." };
          const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
          const items = T.collectElements(document, window);
          const byDesc = new Map(items.map((it) => [it.desc, it.el]));
          const resolveOne = (q) => {
            const ref = q.startsWith("@") ? q.slice(1) : q;
            if (/^e\d+$/i.test(ref)) {
              return document.querySelector(`[data-rose-ref='${ref.toLowerCase()}']`);
            }
            const res = T.resolveTarget(q, items.map((i) => i.desc));
            return res.status === "ok" ? byDesc.get(res.best.desc) : null;
          };
          const el = resolveOne(rawTarget);
          if (!el) {
            return { ok: false, verified: false, doNotClaimDone: true, error: `Drag source '${rawTarget}' not found or ambiguous.` };
          }
          const toEl = toTarget ? resolveOne(toTarget) : null;
          if (toTarget && !toEl) {
            return { ok: false, verified: false, doNotClaimDone: true, error: `Drag target '${toTarget}' not found or ambiguous.` };
          }
          const before = T.pageState(document, window);
          const beforeValue = typeof el.value === "string" ? el.value : "";
          const path = T.dragElement(el, window, { dx, dy, toEl, value });
          await sleep(300);
          const after = T.pageState(document, window);
          const check = T.verifyChange(before, after);
          const valueChanged = typeof el.value === "string" && el.value !== beforeValue;
          return {
            ok: true,
            verified: check.changed || valueChanged,
            doNotClaimDone: !(check.changed || valueChanged),
            dragged: rawTarget,
            to: toTarget || undefined,
            path,
            changeSignals: check.signals,
            valueChanged,
            slider: Boolean(path && path.slider),
            valueBefore: path ? path.valueBefore : undefined,
            valueAfter: path ? path.valueAfter : undefined,
          };
        },
        args: [target, String(args.toTarget || ""), Number(args.dx) || 0, Number(args.dy) || 0,
          args.value == null || args.value === "" ? null : Number(args.value)],
      });
      await pushBadgeToTab(tab.id, tab.active ? "Controlled by Agent" : "Background tab controlled", false);
      return {
        ...(result || { ok: false, error: "Drag failed" }),
        provider: "chrome-extension",
        tabId: tab.id,
        background: !tab.active,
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
      await injectTargeting(tab.id);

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
            el = document.querySelector(`[data-rose-ref='${ref.toLowerCase()}']`);
          }
          if (!el && /^[#.\[>:]/.test(rawTarget)) {
            try {
              el = document.querySelector(rawTarget);
            } catch (_e) {}
          }
          if (!el && window.__roseTargeting) {
            const T = window.__roseTargeting;
            const inputs = T.collectElements(document, window).filter((it) =>
              ["input", "textarea"].includes(it.desc.tag) ||
              it.desc.role === "textbox" ||
              it.el.isContentEditable
            );
            const res = T.resolveTarget(rawTarget, inputs.map((i) => i.desc));
            if (res.status === "ambiguous") {
              return {
                ok: false,
                verified: false,
                doNotClaimDone: true,
                ambiguous: true,
                error: `'${rawTarget}' matches multiple fields equally. Take browser_snapshot and fill the exact @ref.`,
                candidates: res.candidates.map((c) => ({ label: c.desc.label.slice(0, 80), score: c.score })),
              };
            }
            if (res.status === "ok") {
              el = inputs.find((i) => i.desc === res.best.desc).el;
            }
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
          const before = typeof el.value === "string" ? el.value : null;
          el.dispatchEvent(new KeyboardEvent("keydown", { key: k, bubbles: true }));
          el.dispatchEvent(new KeyboardEvent("keyup", { key: k, bubbles: true }));
          const after = typeof el.value === "string" ? el.value : null;
          const valueChanged = before !== null && after !== before;
          // Synthetic key events do not run native default actions (a range
          // slider does not move), so dispatch alone proves nothing. Only a
          // detected value change counts as verified; anything else must be
          // confirmed from page state before claiming success.
          return {
            ok: true,
            key: k,
            targetTag: el.tagName,
            verified: valueChanged,
            doNotClaimDone: !valueChanged,
            valueBefore: before,
            valueAfter: after,
            nextStep: valueChanged
              ? undefined
              : "Key dispatched but no effect detected. Verify from browser_snapshot/browser_get_text before claiming success; for sliders use browser_drag with value instead of arrow keys.",
          };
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
