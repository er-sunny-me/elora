"""Always-on-Top Frameless Floating 2D Elora Avatar HUD with bottom control dock."""
import ctypes
import ctypes.wintypes as wt
import logging
import os
import shutil
import subprocess
import threading
import time
from typing import Any, Dict, Optional

logger = logging.getLogger("rose.desktop_hud")

_GWL_STYLE = -16
_GWL_EXSTYLE = -20
_WS_CAPTION = 0x00C00000
_WS_THICKFRAME = 0x00040000
_WS_EX_LAYERED = 0x00080000
_LWA_COLORKEY = 0x00000001
_COLORKEY_BLACK = 0x00000000
_HWND_TOPMOST = -1
_SWP_NOSIZE = 0x0001
_SWP_NOMOVE = 0x0002
_SWP_FRAMECHANGED = 0x0020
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
    """Vertical frameless HUD: transparent 2D Elora puppet on top, sleek controls below."""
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
    background: #000000;
    color: #f1f5f9;
    user-select: none;
  }}
  .hud-root {{
    width: 100%;
    height: 100%;
    display: flex;
    flex-direction: column;
    align-items: center;
    justify-content: flex-end;
    padding: 0 8px 8px;
    gap: 2px;
    background: #000000;
  }}
  .model-stage {{
    position: relative;
    width: 185px;
    height: 162px;
    flex-shrink: 0;
    background: #000000;
  }}
  .drag-handle {{
    position: absolute;
    inset: 0 0 24px 0;
    -webkit-app-region: drag;
    z-index: 2;
    cursor: move;
  }}
  .model-stage iframe {{
    width: 100%;
    height: 100%;
    border: none;
    background: transparent;
    display: block;
  }}
  .close-mini {{
    position: absolute;
    top: 4px;
    right: -4px;
    z-index: 5;
    -webkit-app-region: no-drag;
    width: 22px;
    height: 22px;
    border-radius: 50%;
    border: 1px solid rgba(255, 255, 255, 0.28);
    background: rgb(16, 22, 36);
    color: #cbd5e1;
    font-size: 12px;
    line-height: 1;
    cursor: pointer;
    opacity: 0.72;
  }}
  .close-mini:hover {{ opacity: 1; background: rgb(225, 29, 72); color: #fff; }}
  .bottom-dock {{
    width: 100%;
    max-width: 256px;
    display: flex;
    flex-direction: column;
    gap: 5px;
    padding: 7px 9px;
    border-radius: 16px;
    background: rgb(15, 21, 36);
    border: 1px solid rgba(56, 189, 248, 0.42);
    -webkit-app-region: no-drag;
  }}
  .bottom-dock.speaking {{ border-color: rgba(52, 211, 153, 0.72); }}
  .bottom-dock.acting {{ border-color: rgba(244, 63, 94, 0.72); }}
  .dock-row {{
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 4px;
  }}
  .status-pill {{
    display: inline-flex;
    align-items: center;
    gap: 5px;
    font-size: 10.5px;
    font-weight: 700;
    color: #bae6fd;
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
    -webkit-app-region: drag;
    cursor: move;
  }}
  .dot {{
    width: 7px;
    height: 7px;
    border-radius: 50%;
    background: #64748b;
    flex-shrink: 0;
  }}
  .dot.live {{ background: #38bdf8; }}
  .dot.speaking {{ background: #34d399; }}
  .dot.acting {{ background: #f43f5e; }}
  .btn-row {{
    display: flex;
    align-items: center;
    gap: 4px;
  }}
  button.pill {{
    border: 1px solid rgba(255, 255, 255, 0.16);
    background: rgb(28, 36, 56);
    color: #e2e8f0;
    border-radius: 999px;
    padding: 3px 7px;
    font-size: 10px;
    font-weight: 600;
    cursor: pointer;
  }}
  button.pill:hover {{ background: rgb(35, 58, 92); }}
  button.pill.primary {{
    border-color: rgba(56, 189, 248, 0.65);
    background: rgb(14, 116, 168);
    color: #f0f9ff;
  }}
  button.pill.danger {{
    border-color: rgba(244, 63, 94, 0.65);
    background: rgb(190, 18, 60);
    color: #ffe4e6;
  }}
  .ask-form {{
    display: flex;
    gap: 4px;
  }}
  .ask-form input {{
    flex: 1;
    min-width: 0;
    border: 1px solid rgba(255, 255, 255, 0.16);
    background: rgb(9, 13, 24);
    color: #f8fafc;
    border-radius: 999px;
    padding: 4px 9px;
    font-size: 11px;
    outline: none;
  }}
  .ask-form input:focus {{ border-color: #38bdf8; }}
</style>
</head>
<body>
  <div class="hud-root">
    <div class="model-stage" title="Elora 2D Avatar (drag to move)">
      <div class="drag-handle"></div>
      <button type="button" class="close-mini" onclick="window.close()" title="Close HUD">×</button>
      <iframe id="avatarFrame" src="/avatar-2d/Elora.html?transparent=1" allowtransparency="true" title="Elora 2D"></iframe>
    </div>
    <div class="bottom-dock" id="bottomDock">
      <div class="dock-row">
        <div class="status-pill">
          <span class="dot" id="stateDot"></span>
          <span id="stateText">Elora · idle</span>
        </div>
        <div class="btn-row">
          <button type="button" id="liveBtn" class="pill primary" onclick="toggleLive()">Live</button>
          <button type="button" id="muteBtn" class="pill" onclick="toggleMute()">Mute</button>
          <button type="button" class="pill" onclick="toggleHelpers()" title="Summon Mint &amp; Star">★</button>
          <button type="button" class="pill" onclick="window.open('http://127.0.0.1:{http_port}/','_blank')" title="Open full Dashboard">↗</button>
        </div>
      </div>
      <form class="ask-form" onsubmit="sendAsk(event)">
        <input id="askInput" placeholder="Ask Elora..." />
        <button type="submit" class="pill primary">Ask</button>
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
    const dock = document.getElementById("bottomDock");
    const dot = document.getElementById("stateDot");
    const label = document.getElementById("stateText");
    const liveBtn = document.getElementById("liveBtn");
    const muteBtn = document.getElementById("muteBtn");
    const active = agentState !== "idle" && agentState !== "error";

    dock.className = "bottom-dock " + (agentState === "speaking" ? "speaking" : agentState === "acting" ? "acting" : "");
    dot.className = "dot " + (agentState === "speaking" ? "speaking" : agentState === "acting" ? "acting" : active ? "live" : "");
    label.textContent = activeAgents > 0 ? ("Elora · " + activeAgents + " live") : ("Elora · " + agentState);
    liveBtn.textContent = active ? "Stop" : "Live";
    liveBtn.className = active ? "pill danger" : "pill primary";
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
    gdi32 = ctypes.windll.gdi32
    try:
        user32.SetProcessDPIAware()
    except Exception:
        pass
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
        hwnd = found_hwnd[0]
        if hwnd:
            style = user32.GetWindowLongW(hwnd, _GWL_STYLE)
            user32.SetWindowLongW(hwnd, _GWL_STYLE, style & ~_WS_CAPTION & ~_WS_THICKFRAME)
            ex_style = user32.GetWindowLongW(hwnd, _GWL_EXSTYLE)
            user32.SetWindowLongW(hwnd, _GWL_EXSTYLE, ex_style | _WS_EX_LAYERED)
            user32.SetLayeredWindowAttributes(hwnd, _COLORKEY_BLACK, 0, _LWA_COLORKEY)
            user32.SetWindowPos(
                hwnd,
                _HWND_TOPMOST,
                0,
                0,
                0,
                0,
                _SWP_NOMOVE | _SWP_NOSIZE | _SWP_FRAMECHANGED | _SWP_SHOWWINDOW,
            )
            rect = wt.RECT()
            user32.GetWindowRect(hwnd, ctypes.byref(rect))
            w = max(120, rect.right - rect.left)
            h = max(120, rect.bottom - rect.top)
            rgn = gdi32.CreateRoundRectRgn(8, 38, w - 8, h - 8, 22, 22)
            user32.SetWindowRgn(hwnd, rgn, True)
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
                "--window-size=280,335",
                "--disable-gpu-compositing",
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
