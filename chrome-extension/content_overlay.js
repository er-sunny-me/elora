(() => {
  if (window.__ELORA_BADGE_INSTALLED__) return;
  window.__ELORA_BADGE_INSTALLED__ = true;

  const HOST_ID = "elora-agent-control-host";
  let currentState = { active: false, statusText: "", working: false, groupTitle: "Elora Agent" };

  function ensureHost() {
    let host = document.getElementById(HOST_ID);
    if (!host) {
      host = document.createElement("div");
      host.id = HOST_ID;
      host.style.cssText = [
        "position: fixed",
        "inset: 0",
        "pointer-events: none",
        "z-index: 2147483647",
        "display: block",
      ].join(";");
      const shadow = host.attachShadow({ mode: "open" });
      shadow.innerHTML = `
        <style>
          .frame {
            position: fixed;
            inset: 0;
            pointer-events: none;
            box-sizing: border-box;
            border-top: 3px solid rgba(34, 211, 238, 0.92);
            box-shadow: inset 0 4px 18px rgba(34, 211, 238, 0.22);
            transition: opacity 160ms ease;
          }
          .pill {
            position: fixed;
            top: 8px;
            left: 50%;
            transform: translateX(-50%);
            display: inline-flex;
            align-items: center;
            gap: 8px;
            padding: 6px 14px;
            border-radius: 999px;
            background: rgba(11, 18, 32, 0.94);
            color: #ecfeff;
            border: 1.5px solid rgba(34, 211, 238, 0.9);
            box-shadow: 0 6px 20px rgba(2, 6, 23, 0.45);
            font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
            font-size: 12px;
            font-weight: 600;
            letter-spacing: 0.2px;
            line-height: 1.2;
            pointer-events: none;
            user-select: none;
            backdrop-filter: blur(8px);
          }
          .dot {
            width: 8px;
            height: 8px;
            border-radius: 50%;
            background: #34d399;
            box-shadow: 0 0 8px #34d399;
            flex-shrink: 0;
          }
          .dot.working {
            background: #22d3ee;
            box-shadow: 0 0 10px #22d3ee;
            animation: eloraPulse 1s infinite ease-in-out;
          }
          .group-tag {
            padding: 2px 7px;
            border-radius: 999px;
            background: rgba(34, 211, 238, 0.16);
            color: #67e8f9;
            font-size: 11px;
            font-weight: 600;
          }
          .status {
            color: #cbd5e1;
            font-weight: 500;
            max-width: 240px;
            white-space: nowrap;
            overflow: hidden;
            text-overflow: ellipsis;
          }
          @keyframes eloraPulse {
            0%, 100% { transform: scale(1); opacity: 1; }
            50% { transform: scale(1.35); opacity: 0.65; }
          }
        </style>
        <div class="frame" part="frame"></div>
        <div class="pill" part="pill">
          <span class="dot"></span>
          <span class="title">Controlled by Elora Agent</span>
          <span class="group-tag"></span>
          <span class="status"></span>
        </div>
      `;
      (document.documentElement || document.body).appendChild(host);
    }
    return host;
  }

  function render(state) {
    currentState = { ...currentState, ...(state || {}) };
    if (!currentState.active) {
      const existing = document.getElementById(HOST_ID);
      if (existing) existing.remove();
      return;
    }
    const host = ensureHost();
    const shadow = host.shadowRoot;
    if (!shadow) return;
    const dot = shadow.querySelector(".dot");
    const groupEl = shadow.querySelector(".group-tag");
    const statusEl = shadow.querySelector(".status");
    if (dot) {
      dot.classList.toggle("working", Boolean(currentState.working));
    }
    if (groupEl) {
      const g = String(currentState.groupTitle || "Elora Agent").trim();
      groupEl.textContent = g;
      groupEl.style.display = g ? "inline-block" : "none";
    }
    if (statusEl) {
      const st = String(currentState.statusText || "").trim();
      statusEl.textContent = st ? `• ${st}` : "";
      statusEl.style.display = st ? "inline-block" : "none";
    }
  }

  chrome.runtime.onMessage.addListener((msg, _sender, sendResponse) => {
    if (msg && msg.type === "elora_badge") {
      render(msg.state || {});
      sendResponse({ ok: true });
      return true;
    }
    return false;
  });

  // Query background on load/switch so newly opened or switched-to controlled tabs show badge immediately
  try {
    chrome.runtime.sendMessage({ type: "elora_query_tab_badge" }, (resp) => {
      if (chrome.runtime.lastError) return;
      if (resp && resp.active) {
        render(resp);
      }
    });
  } catch (_err) {}
})();
