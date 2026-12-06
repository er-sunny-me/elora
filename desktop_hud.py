"""Always-on-Top Mini Floating Desktop HUD Pill featuring the 2D Elora Avatar."""
import ctypes
import logging
import os
import shutil
import subprocess
import threading
import time
from typing import Any, Dict, Optional

logger = logging.getLogger("rose.desktop_hud")

_HWND_TOPMOST = -1
_SWP_NOSIZE = 0x0001
_SWP_NOMOVE = 0x0002
_SWP_SHOWWINDOW = 0x0040


def find_chromium_exe() -> Optional[str]:
    """Locate Microsoft Edge or Google Chrome executable for App-mode HUD pill."""
    for name in ("msedge", "chrome"):
        found = shutil.which(name)
        if found:
            return found
    if os.name == "nt":
        candidates = [
            os.path.join(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)"), "Microsoft", "Edge", "Application", "msedge.exe"),
            os.path.join(os.environ.get("ProgramFiles", r"C:\Program Files"), "Microsoft", "Edge", "Application", "msedge.exe"),
            os.path.join(os.environ.get("ProgramFiles", r"C:\Program Files"), "Google", "Chrome", "Application", "chrome.exe"),
            os.path.join(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)"), "Google", "Chrome", "Application", "chrome.exe"),
            os.path.join(os.environ.get("LOCALAPPDATA", ""), "Google", "Chrome", "Application", "chrome.exe"),
        ]
        for path in candidates:
            if path and os.path.isfile(path):
                return path
    return None


def build_desktop_hud_html(http_port: int, ws_port: int) -> str:
    """Return the self-contained HTML capsule for /desktop-hud powered by /avatar-2d/Elora.html."""
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>Elora HUD</title>
<style>
  * {{ box-sizing: border-box; }}
  html, body {{
    margin: 0;
    width: 100%;
    height: 100%;
    overflow: hidden;
    font-family: "Segoe UI", system-ui, sans-serif;
    background: #0c101b;
    color: #f1f5f9;
  }}
  .capsule {{
    height: 100%;
    display: flex;
    align-items: center;
    gap: 10px;
    padding: 8px 10px;
    background: radial-gradient(circle at 18% 35%, rgba(56, 189, 248, 0.16), rgba(12, 16, 27, 0.98) 65%);
    border: 1px solid rgba(56, 189, 248, 0.34);
  }}
  .avatar-wrap {{
    position: relative;
    width: 82px;
    height: 82px;
    flex-shrink: 0;
    border-radius: 50%;
    overflow: hidden;
    border: 2px solid rgba(56, 189, 248, 0.5);
    background: radial-gradient(circle, rgba(244, 239, 232, 0.14), rgba(15, 23, 42, 0.9));
    box-shadow: 0 0 18px rgba(56, 189, 248, 0.25);
    transition: border-color 0.2s ease, box-shadow 0.2s ease;
  }}
  .avatar-wrap.speaking {{
    border-color: #34d399;
    box-shadow: 0 0 22px rgba(52, 211, 153, 0.45);
  }}
  .avatar-wrap.acting {{
    border-color: #f43f5e;
    box-shadow: 0 0 22px rgba(244, 63, 94, 0.45);
  }}
  .avatar-wrap iframe {{
    width: 100%;
    height: 100%;
    border: none;
    background: transparent;
  }}
  .controls {{
    flex: 1;
    min-width: 0;
    display: flex;
    flex-direction: column;
    gap: 6px;
  }}
  .top-strip {{
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 6px;
    -webkit-app-region: drag;
    cursor: move;
  }}
  .status-pill {{
    display: inline-flex;
    align-items: center;
    gap: 6px;
    font-size: 11.5px;
    font-weight: 700;
    color: #bae6fd;
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
  }}
  .dot {{
    width: 8px;
    height: 8px;
    border-radius: 50%;
    background: #64748b;
    flex-shrink: 0;
  }}
  .dot.live {{ background: #38bdf8; box-shadow: 0 0 8px #38bdf8; }}
  .dot.speaking {{ background: #34d399; box-shadow: 0 0 8px #34d399; }}
  .dot.acting {{ background: #f43f5e; box-shadow: 0 0 8px #f43f5e; }}
  .btn-row {{
    display: flex;
    align-items: center;
    gap: 5px;
    -webkit-app-region: no-drag;
  }}
  button {{
    border: 1px solid rgba(255, 255, 255, 0.14);
    background: rgba(255, 255, 255, 0.06);
    color: #e2e8f0;
    border-radius: 999px;
    padding: 3px 9px;
    font-size: 11px;
    font-weight: 600;
    cursor: pointer;
  }}
  button:hover {{ background: rgba(56, 189, 248, 0.22); }}
  button.primary {{
    border-color: rgba(56, 189, 248, 0.55);
    background: rgba(14, 165, 233, 0.26);
    color: #e0f2fe;
  }}
  button.danger {{
    border-color: rgba(244, 63, 94, 0.55);
    background: rgba(244, 63, 94, 0.22);
    color: #fecdd3;
  }}
  .ask-form {{
    display: flex;
    gap: 5px;
    -webkit-app-region: no-drag;
  }}
  .ask-form input {{
    flex: 1;
    min-width: 0;
    border: 1px solid rgba(255, 255, 255, 0.14);
    background: rgba(2, 6, 23, 0.72);
    color: #f8fafc;
    border-radius: 999px;
    padding: 4px 10px;
    font-size: 11.5px;
    outline: none;
  }}
  .ask-form input:focus {{
    border-color: #38bdf8;
  }}
</style>
</head>
<body>
  <div class="capsule">
    <div class="avatar-wrap" id="avatarWrap" title="Elora 2D Avatar">
      <iframe id="avatarFrame" src="/avatar-2d/Elora.html?transparent=1" title="Elora 2D"></iframe>
    </div>
    <div class="controls">
      <div class="top-strip">
        <div class="status-pill">
          <span class="dot" id="stateDot"></span>
          <span id="stateText">Elora · Idle</span>
        </div>
        <button type="button" style="padding:1px 6px;-webkit-app-region:no-drag;" onclick="window.open('http://127.0.0.1:{http_port}/','_blank')" title="Open full Dashboard">↗</button>
      </div>
      <div class="btn-row">
        <button type="button" id="liveBtn" class="primary" onclick="toggleLive()">Live</button>
        <button type="button" id="muteBtn" onclick="toggleMute()">Mute</button>
        <button type="button" id="helperBtn" onclick="toggleHelpers()" title="Summon Mint &amp; Star helpers">Helpers</button>
      </div>
      <form class="ask-form" onsubmit="sendAsk(event)">
        <input id="askInput" placeholder="Ask Elora..." />
        <button type="submit" class="primary">Ask</button>
      </form>
    </div>
  </div>
<script>
  const API_BASE = "";
  let agentState = "idle";
  let muted = false;
  let clientId = "hud-" + Math.random().toString(36).slice(2, 9);
  let helpersOn = false;

  function syncAvatar() {{
    const frame = document.getElementById("avatarFrame");
    const api = frame && frame.contentWindow && frame.contentWindow.eloraAvatar;
    if (!api) return;
    const mode = agentState === "speaking" ? "talk"
      : (agentState === "listening" || agentState === "connecting" || agentState === "acting") ? "listen"
      : "idle";
    api.setMode(mode);
  }}

  function setUiState(st, isMuted, activeAgents) {{
    agentState = st || "idle";
    muted = Boolean(isMuted);
    const wrap = document.getElementById("avatarWrap");
    const dot = document.getElementById("stateDot");
    const label = document.getElementById("stateText");
    const liveBtn = document.getElementById("liveBtn");
    const muteBtn = document.getElementById("muteBtn");
    const active = agentState !== "idle" && agentState !== "error";

    wrap.className = "avatar-wrap " + (agentState === "speaking" ? "speaking" : agentState === "acting" ? "acting" : "");
    dot.className = "dot " + (agentState === "speaking" ? "speaking" : agentState === "acting" ? "acting" : active ? "live" : "");
    label.textContent = activeAgents > 0 ? ("Elora · " + activeAgents + " agents") : ("Elora · " + agentState);
    liveBtn.textContent = active ? "Stop" : "Live";
    liveBtn.className = active ? "danger" : "primary";
    muteBtn.textContent = muted ? "Unmute" : "Mute";
    syncAvatar();
  }}

  async function postJson(path, body) {{
    const r = await fetch(API_BASE + path, {{
      method: "POST",
      headers: {{ "Content-Type": "application/json" }},
      body: JSON.stringify(body || {{}})
    }});
    return r.json();
  }}

  async function toggleLive() {{
    const active = agentState !== "idle" && agentState !== "error";
    await postJson(active ? "/api/session/stop" : "/api/session/start", {{ clientId }});
  }}

  async function toggleMute() {{
    await postJson("/api/session/mute", {{}});
  }}

  function toggleHelpers() {{
    const frame = document.getElementById("avatarFrame");
    const api = frame && frame.contentWindow && frame.contentWindow.eloraAvatar;
    if (!api) return;
    helpersOn = !helpersOn;
    api.summon(helpersOn);
  }}

  async function sendAsk(ev) {{
    ev.preventDefault();
    const inp = document.getElementById("askInput");
    const text = (inp.value || "").trim();
    if (!text) return;
    inp.value = "";
    await postJson("/api/chat", {{ text }});
  }}

  function connectWs() {{
    const ws = new WebSocket("ws://127.0.0.1:{ws_port}");
    ws.onmessage = (evt) => {{
      if (typeof evt.data !== "string") return;
      try {{
        const msg = JSON.parse(evt.data);
        if (msg.type === "snapshot") {{
          const s = msg.snapshot || {{}};
          const runs = (s.multiAgent && s.multiAgent.runs) || [];
          const active = runs.filter(r => r.status === "RUNNING" || r.status === "QUEUED").length;
          setUiState(s.state, s.muted, active);
        }} else if (msg.type === "state") {{
          setUiState(msg.state, msg.muted, 0);
        }} else if (msg.type === "amplitude") {{
          const frame = document.getElementById("avatarFrame");
          const api = frame && frame.contentWindow && frame.contentWindow.eloraAvatar;
          if (api && agentState === "speaking") {{
            api.setMouth(Math.min(1, Number(msg.speaker || 0) * 1.8));
          }}
        }} else if (msg.type === "multi_agent_update") {{
          const frame = document.getElementById("avatarFrame");
          const api = frame && frame.contentWindow && frame.contentWindow.eloraAvatar;
          const run = msg.run;
          if (api && run) {{
            api.summon(run.status === "RUNNING" || run.status === "QUEUED");
          }}
        }}
      }} catch {{}}
    }};
    ws.onclose = () => setTimeout(connectWs, 1500);
  }}
  document.getElementById("avatarFrame").addEventListener("load", syncAvatar);
  connectWs();
</script>
</body>
</html>
"""


def _pin_window_topmost_by_title(title_substr: str = "Elora HUD", timeout_s: float = 5.0) -> bool:
    if os.name != "nt":
        return False
    user32 = ctypes.windll.user32
    found_hwnd = [0]

    @ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
    def enum_cb(hwnd, _lp):
        if not user32.IsWindowVisible(hwnd):
            return True
        ln = user32.GetWindowTextLengthW(hwnd)
        if ln <= 0:
            return True
        buf = ctypes.create_unicode_buffer(ln + 1)
        user32.GetWindowTextW(hwnd, buf, ln + 1)
        if title_substr.lower() in (buf.value or "").lower():
            found_hwnd[0] = hwnd
            return False
        return True

    deadline = time.time() + timeout_s
    while time.time() < deadline:
        found_hwnd[0] = 0
        user32.EnumWindows(enum_cb, 0)
        if found_hwnd[0]:
            user32.SetWindowPos(
                found_hwnd[0],
                _HWND_TOPMOST,
                0,
                0,
                0,
                0,
                _SWP_NOMOVE | _SWP_NOSIZE | _SWP_SHOWWINDOW,
            )
            return True
        time.sleep(0.25)
    return False


class DesktopHudController:
    """Manages launching and closing the Always-on-Top Floating Desktop HUD Pill."""

    def __init__(self, http_port: int = 8765, profile_dir: Optional[str] = None):
        self.http_port = http_port
        if profile_dir:
            self.profile_dir = profile_dir
        else:
            from workspace_manager import get_workspace_paths

            self.profile_dir = os.path.join(get_workspace_paths()["config_dir"], "hud_profile")
        self._lock = threading.Lock()
        self._proc: Optional[subprocess.Popen] = None

    @staticmethod
    def is_disabled() -> bool:
        return os.environ.get("ROSE_DISABLE_DESKTOP_HUD", "").strip().lower() in ("1", "true", "yes")

    def is_open(self) -> bool:
        with self._lock:
            return self._proc is not None and self._proc.poll() is None

    def show(self) -> Dict[str, Any]:
        url = f"http://127.0.0.1:{self.http_port}/desktop-hud"
        if self.is_disabled():
            return {"ok": True, "disabled": True, "open": False, "url": url}
        with self._lock:
            if self._proc is not None and self._proc.poll() is None:
                threading.Thread(target=_pin_window_topmost_by_title, daemon=True).start()
                return {"ok": True, "open": True, "alreadyOpen": True, "url": url}
            exe = find_chromium_exe()
            if not exe:
                return {"ok": False, "error": "Edge or Chrome executable not found for App-mode HUD.", "url": url}
            os.makedirs(self.profile_dir, exist_ok=True)
            cmd = [
                exe,
                f"--app={url}",
                f"--user-data-dir={self.profile_dir}",
                "--window-size=380,148",
                "--no-first-run",
                "--disable-features=TranslateUI",
            ]
            self._proc = subprocess.Popen(cmd)
        threading.Thread(target=_pin_window_topmost_by_title, daemon=True, name="RoseHudPin").start()
        return {"ok": True, "open": True, "url": url}

    def close(self) -> Dict[str, Any]:
        with self._lock:
            proc = self._proc
            self._proc = None
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=2.0)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
        return {"ok": True, "open": False}

    def toggle(self) -> Dict[str, Any]:
        if self.is_open():
            return self.close()
        return self.show()

    def status(self) -> Dict[str, Any]:
        return {
            "open": self.is_open(),
            "url": f"http://127.0.0.1:{self.http_port}/desktop-hud",
            "chromiumAvailable": bool(find_chromium_exe()),
        }
