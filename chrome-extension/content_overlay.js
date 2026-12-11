(() => {
  if (window.__ROSE_BADGE_INSTALLED__) return;
  window.__ROSE_BADGE_INSTALLED__ = true;

  const HOST_ID = "rose-agent-control-host";
  let currentState = { active: false, statusText: "", working: false, groupTitle: "Rose Agent" };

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
            animation: rosePulse 1s infinite ease-in-out;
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
          @keyframes rosePulse {
            0%, 100% { transform: scale(1); opacity: 1; }
            50% { transform: scale(1.35); opacity: 0.65; }
          }
        </style>
        <div class="frame" part="frame"></div>
        <div class="pill" part="pill">
          <span class="dot"></span>
          <span class="title">Controlled by Rose Agent</span>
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
      const g = String(currentState.groupTitle || "Rose Agent").trim();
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
    if (msg && msg.type === "rose_badge") {
      render(msg.state || {});
      sendResponse({ ok: true });
      return true;
    }
    return false;
  });

  // Query background on load/switch so newly opened or switched-to controlled tabs show badge immediately
  try {
    chrome.runtime.sendMessage({ type: "rose_query_tab_badge" }, (resp) => {
      if (chrome.runtime.lastError) return;
      if (resp && resp.active) {
        render(resp);
      }
    });
  } catch (_err) {}
})();

// ---------------------------------------------------------------------------
// Save-password detection: when a login is submitted on a page, send the
// credentials to the Rose background worker, which forwards them ONLY to
// the local Rose backend (127.0.0.1). Nothing is logged, nothing is sent
// anywhere else, and nothing is saved until the user clicks Save in the
// Rose dashboard popup.
// ---------------------------------------------------------------------------
(() => {
  if (window.__ROSE_VAULT_DETECT_INSTALLED__) return;
  window.__ROSE_VAULT_DETECT_INSTALLED__ = true;

  // Never offer to save logins for local pages (the Rose dashboard's own
  // API-key fields are password inputs too).
  const host = String(location.hostname || "").toLowerCase();
  if (host === "127.0.0.1" || host === "localhost" || host === "::1" || host.endsWith(".local")) {
    return;
  }

  const recent = new Map(); // origin + username -> timestamp (30s dedupe)

  function isVisible(el) {
    if (!el) return false;
    const rect = el.getBoundingClientRect();
    return rect.width > 0 && rect.height > 0;
  }

  function passwordFieldIn(scope) {
    const fields = Array.from(scope.querySelectorAll('input[type="password"]'));
    return (
      fields.find((f) => {
        const ac = String(f.getAttribute("autocomplete") || "").toLowerCase();
        return f.value && !ac.includes("one-time-code") && isVisible(f);
      }) || null
    );
  }

  function usernameFieldIn(scope, passField) {
    const candidates = Array.from(
      scope.querySelectorAll(
        'input[type="email"], input[type="text"], input[type="tel"], input:not([type])'
      )
    ).filter((f) => f.value && f !== passField && isVisible(f));
    if (!candidates.length) return null;
    const scored = candidates.map((f) => {
      const ac = String(f.getAttribute("autocomplete") || "").toLowerCase();
      const hint = `${f.name || ""} ${f.id || ""} ${f.placeholder || ""}`.toLowerCase();
      let score = 0;
      if (ac.includes("username") || ac.includes("email")) score += 4;
      if (f.type === "email") score += 3;
      if (/user|email|login|account|phone|mobile/.test(hint)) score += 2;
      // The login id almost always sits just before the password field.
      if (passField && f.compareDocumentPosition(passField) & Node.DOCUMENT_POSITION_FOLLOWING) {
        score += 1;
      }
      return { f, score };
    });
    scored.sort((a, b) => b.score - a.score);
    return scored[0].f;
  }

  function capture(scope) {
    try {
      const passField = passwordFieldIn(scope || document);
      if (!passField || !passField.value) return;
      const form = passField.form || scope || document;
      const userField = usernameFieldIn(form, passField) || usernameFieldIn(document, passField);
      const username = userField ? String(userField.value || "").trim() : "";
      const key = `${location.origin}|${username.toLowerCase()}`;
      const now = Date.now();
      if (now - (recent.get(key) || 0) < 30000) return;
      recent.set(key, now);
      chrome.runtime.sendMessage(
        {
          type: "rose_vault_save_candidate",
          // Origin + path only: query strings can carry tokens.
          siteUrl: location.origin + location.pathname,
          username,
          password: passField.value,
        },
        () => {
          void chrome.runtime.lastError;
        }
      );
    } catch (_err) {
      // Detection must never break the page.
    }
  }

  // Classic form submission (Enter key or submit button).
  document.addEventListener(
    "submit",
    (event) => {
      capture(event.target instanceof HTMLFormElement ? event.target : document);
    },
    true
  );

  // SPA logins often submit via a plain button click with no form submit.
  document.addEventListener(
    "click",
    (event) => {
      const target = event.target instanceof Element ? event.target : null;
      if (!target) return;
      const button = target.closest(
        'button, input[type="submit"], input[type="button"], [role="button"]'
      );
      if (!button) return;
      const label = `${button.textContent || ""} ${button.value || ""} ${
        button.getAttribute("aria-label") || ""
      }`.toLowerCase();
      const isSubmit = button.type === "submit";
      const looksLikeLogin =
        /sign\s*in|log\s*in|login|continue|next|submit/.test(label);
      if (!isSubmit && !looksLikeLogin) return;
      capture(button.form || document);
    },
    true
  );
})();
