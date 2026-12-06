"""Always-on-Top Native Transparent 2D Elora Avatar HUD using Elora.inp + PIL + Tkinter.

Interaction model:
- Transparent background (#010203 Win32 colorkey) so only the 2D Elora puppet floats on screen.
- Left-click on Elora toggles the floating control dock neatly below her.
- Right-click hold & drag moves Elora anywhere on the screen.
"""
import ctypes
import io
import json
import logging
import math
import os
import queue
import shutil
import struct
import threading
import time
import webbrowser
from typing import Any, Callable, Dict, List, Optional, Tuple
from PIL import Image, ImageTk

logger = logging.getLogger("rose.desktop_hud")

_TRANSPARENT_KEY = "#010203"
_TRANSPARENT_RGB = (1, 2, 3)


def _clamp(v: float, lo: float = 0.0, hi: float = 1.0) -> float:
    return lo if v < lo else (hi if v > hi else v)


def _smooth(t: float) -> float:
    return t * t * (3.0 - 2.0 * t)


def find_chromium_exe() -> Optional[str]:
    """Locate Microsoft Edge or Google Chrome executable."""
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


def load_elora_inp(inp_path: str) -> Tuple[Dict[str, Any], List[Image.Image]]:
    """Decode binary TRNSRTS/TEX_SECT Inochi2D puppet file into node graph + PNG textures."""
    with open(inp_path, "rb") as f:
        data = f.read()
    if data[:8] != b"TRNSRTS\x00":
        raise ValueError("Invalid Elora.inp puppet header")
    off = 8
    jlen = struct.unpack_from(">I", data, off)[0]
    off += 4
    puppet = json.loads(data[off : off + jlen].decode("utf-8"))
    off += jlen
    if data[off : off + 8] != b"TEX_SECT":
        raise ValueError("Missing TEX_SECT section in Elora.inp")
    off += 8
    total = struct.unpack_from(">I", data, off)[0]
    off += 4
    atlas: List[Image.Image] = []
    for _ in range(total):
        tlen = struct.unpack_from(">I", data, off)[0]
        off += 5
        img = Image.open(io.BytesIO(data[off : off + tlen])).convert("RGBA")
        atlas.append(img)
        off += tlen
    return puppet, atlas


class EloraPuppetRenderer:
    """Composites live animated frames of Elora.inp with transparent alpha."""

    def __init__(self, inp_path: str, width: int = 196, height: int = 180):
        self.puppet, self.atlas = load_elora_inp(inp_path)
        self.width = width
        self.height = height
        self.tree: List[Dict[str, Any]] = []
        self.by_id: Dict[int, Dict[str, Any]] = {}
        self.parts: List[Dict[str, Any]] = []

        def visit(node: Dict[str, Any], parent: Optional[Dict[str, Any]]) -> None:
            ref = {
                "node": node,
                "parent": parent,
                "pose": {},
                "mat": (1.0, 0.0, 0.0, 1.0, 0.0, 0.0),
            }
            self.tree.append(ref)
            self.by_id[node["uuid"]] = ref
            if node.get("type") == "Part":
                self.parts.append(ref)
            for child in node.get("children") or []:
                visit(child, ref)

        visit(self.puppet["nodes"], None)
        self.parts.sort(key=lambda r: float(r["node"].get("zsort", 0.0)), reverse=True)
        self.drivers = {p["name"]: p for p in self.puppet.get("param", [])}
        self.prop_map = {
            "transform.t.x": "x",
            "transform.t.y": "y",
            "transform.r.z": "r",
            "transform.s.x": "sx",
            "transform.s.y": "sy",
            "opacity": "alpha",
        }

        self.mode = "idle"
        self.show_helpers = False
        self.look_x = 0.0
        self.look_y = 0.0
        self.mouth: Optional[float] = None
        self._mint = 0.0
        self._star = 0.0
        self._listen = 0.0
        self._nap = 0.0
        self._birth = -10.0
        self._t0 = time.perf_counter()
        self._last = self._t0

    def trigger_helpers(self, show: bool) -> None:
        show_b = bool(show)
        if show_b != self.show_helpers:
            self.show_helpers = show_b
            self._birth = time.perf_counter() - self._t0

    def _skin(self, values: Dict[str, float]) -> None:
        for item in self.tree:
            tr = item["node"].get("transform") or {}
            t = tr.get("trans", [0.0, 0.0, 0.0])
            r = tr.get("rot", [0.0, 0.0, 0.0])
            s = tr.get("scale", [1.0, 1.0])
            item["pose"] = {
                "x": float(t[0]),
                "y": float(t[1]),
                "r": float(r[2]) if len(r) > 2 else 0.0,
                "sx": float(s[0]),
                "sy": float(s[1]),
                "alpha": float(item["node"].get("opacity", 1.0)),
            }

        for key, p in self.drivers.items():
            lo = float(p["min"][0])
            hi = float(p["max"][0])
            v = _clamp(float(values.get(key, p["defaults"][0])), lo, hi)
            points = p["axis_points"][0]
            x = (v - lo) / (hi - lo) if hi != lo else 0.0
            i = 0
            while i < len(points) - 2 and x > points[i + 1]:
                i += 1
            denom = points[i + 1] - points[i]
            w = (x - points[i]) / denom if denom != 0 else 0.0
            for b in p.get("bindings", []):
                node_ref = self.by_id.get(b["node"])
                if not node_ref:
                    continue
                pose = node_ref["pose"]
                k = self.prop_map.get(b["param_name"])
                if not k:
                    continue
                a = float(b["values"][i][0])
                val = a + (float(b["values"][i + 1][0]) - a) * w
                if k in ("sx", "sy", "alpha"):
                    pose[k] *= val
                else:
                    pose[k] += val

        for item in self.tree:
            p = item["pose"]
            c = math.cos(p["r"])
            s = math.sin(p["r"])
            la, lb = c * p["sx"], s * p["sx"]
            lc, ld = -s * p["sy"], c * p["sy"]
            le, lf = p["x"], p["y"]
            par = item["parent"]
            if par is None:
                item["mat"] = (la, lb, lc, ld, le, lf)
            else:
                pa, pb, pc, pd, pe, pf = par["mat"]
                item["mat"] = (
                    pa * la + pc * lb,
                    pb * la + pd * lb,
                    pa * lc + pc * ld,
                    pb * lc + pd * ld,
                    pa * le + pc * lf + pe,
                    pb * le + pd * lf + pf,
                )

    def render_rgba(self) -> Image.Image:
        now = time.perf_counter()
        t = now - self._t0
        dt = min(0.08, max(0.0, now - self._last))
        self._last = now

        settle = 1.0 - math.exp(-dt * 6.0)
        self._listen += ((1.0 if self.mode == "listen" else 0.0) - self._listen) * settle
        self._nap += ((1.0 if self.mode == "nap" else 0.0) - self._nap) * settle
        age = t - self._birth
        self._mint += ((1.0 if self.show_helpers else 0.0) - self._mint) * (1.0 - math.exp(-dt * 7.0))
        self._star += ((1.0 if (self.show_helpers and age > 0.14) else 0.0) - self._star) * (1.0 - math.exp(-dt * 6.0))

        cycle = t % 4.8
        blink = _clamp(1.0 - abs(cycle - 3.35) / 0.105)
        wave = (
            math.sin(math.pi * _clamp(age / 1.2)) * (0.85 + 0.15 * math.sin(age * 18.0))
            if (self.show_helpers and age < 1.2)
            else 0.0
        )
        voice = (
            self.mouth
            if self.mouth is not None
            else (_clamp(0.42 + 0.32 * math.sin(t * 14.0) + 0.24 * math.sin(t * 25.0)) if self.mode == "talk" else 0.0)
        )
        self._skin(
            {
                "Look X": self.look_x * (1.0 - self._nap),
                "Look Y": self.look_y * (1.0 - self._nap),
                "Blink": blink * (1.0 - self._nap),
                "Voice": voice,
                "Breath": math.sin(t * (1.8 - self._nap * 0.6)) * 0.87,
                "Wings": math.sin(t * (2.35 - self._nap * 0.5)) * (0.7 - self._nap * 0.4),
                "Wave": wave,
                "Hop": max(0.0, math.sin(math.pi * _clamp(age / 0.48))) if self.show_helpers else 0.0,
                "Mint spawn": _smooth(self._mint),
                "Star spawn": _smooth(self._star),
                "Mint float": math.sin(t * 2.1),
                "Star float": math.sin(t * 1.8 + 0.8),
                "Sleep": self._nap,
                "Listen": self._listen,
            }
        )

        W, H = self.width, self.height
        scale = min(W / 465.0, H / 421.0)
        cx = W / 2.0
        cy = H / 2.0 + scale * 46.0

        canvas = Image.new("RGBA", (W, H), (0, 0, 0, 0))
        for item in self.parts:
            alpha = float(item["pose"].get("alpha", 1.0))
            if alpha < 0.01:
                continue
            node = item["node"]
            tex_idx = int((node.get("textures") or [0])[0])
            if tex_idx < 0 or tex_idx >= len(self.atlas):
                continue
            src = self.atlas[tex_idx]
            verts = node["mesh"]["verts"]
            vx, vy = float(verts[0]), float(verts[1])
            mw = max(1.0, float(verts[2]) - vx)
            mh = max(1.0, float(verts[5]) - vy)
            sx_tex = mw / max(1.0, float(src.width))
            sy_tex = mh / max(1.0, float(src.height))

            ma, mb, mc, md, me, mf = item["mat"]
            A = scale * ma * sx_tex
            B = scale * mb * sx_tex
            C = scale * mc * sy_tex
            D = scale * md * sy_tex
            E = scale * (ma * vx + mc * vy + me) + cx
            F = scale * (mb * vx + md * vy + mf) + cy

            det = A * D - B * C
            if abs(det) < 1e-8:
                continue
            invA = D / det
            invC = -C / det
            invE = (C * F - D * E) / det
            invB = -B / det
            invD = A / det
            invF = (B * E - A * F) / det

            if alpha < 0.99:
                r_c, g_c, b_c, a_c = src.split()
                a_c = a_c.point(lambda x: int(x * _clamp(alpha)))
                tex_img = Image.merge("RGBA", (r_c, g_c, b_c, a_c))
            else:
                tex_img = src

            layer = tex_img.transform(
                (W, H),
                Image.Transform.AFFINE,
                (invA, invC, invE, invB, invD, invF),
                resample=Image.Resampling.BILINEAR,
            )
            canvas.alpha_composite(layer)

        return canvas

    def render_colorkey_rgb(self) -> Image.Image:
        rgba = self.render_rgba()
        bg = Image.new("RGB", rgba.size, _TRANSPARENT_RGB)
        alpha = rgba.getchannel("A")
        hard_mask = alpha.point(lambda a: 255 if a >= 90 else 0)
        bg.paste(rgba.convert("RGB"), (0, 0), hard_mask)
        return bg


def build_desktop_hud_html(http_port: int, ws_port: int) -> str:
    """Browser fallback/embedded page for /desktop-hud with vertical 2D model + bottom dock."""
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>Elora HUD</title>
<style>
  * {{ box-sizing: border-box; }}
  html, body {{
    margin: 0; width: 100%; height: 100%; overflow: hidden;
    font-family: "Segoe UI", system-ui, sans-serif;
    background: transparent; color: #f1f5f9; user-select: none;
  }}
  .hud-root {{
    width: 100%; height: 100%; display: flex; flex-direction: column;
    align-items: center; justify-content: flex-end; padding: 6px; gap: 4px;
    background: rgba(12, 16, 28, 0.92);
  }}
  .model-stage {{ position: relative; width: 185px; height: 170px; cursor: pointer; }}
  .model-stage iframe {{ width: 100%; height: 100%; border: none; background: transparent; pointer-events: none; }}
  .bottom-dock {{
    width: 100%; max-width: 260px; display: none; flex-direction: column; gap: 5px;
    padding: 7px 9px; border-radius: 16px; background: rgb(15, 21, 36);
    border: 1px solid rgba(56, 189, 248, 0.42);
  }}
  .bottom-dock.open {{ display: flex; }}
  .dock-row {{ display: flex; align-items: center; justify-content: space-between; gap: 4px; }}
  .status-pill {{ display: inline-flex; align-items: center; gap: 5px; font-size: 11px; font-weight: 700; color: #bae6fd; }}
  .dot {{ width: 7px; height: 7px; border-radius: 50%; background: #38bdf8; }}
  button.pill {{
    border: 1px solid rgba(255,255,255,0.16); background: rgb(28,36,56); color: #e2e8f0;
    border-radius: 999px; padding: 3px 8px; font-size: 10.5px; font-weight: 600; cursor: pointer;
  }}
  button.pill.primary {{ background: rgb(14,116,168); color: #f0f9ff; }}
  .ask-form {{ display: flex; gap: 4px; }}
  .ask-form input {{
    flex: 1; border: 1px solid rgba(255,255,255,0.16); background: rgb(9,13,24);
    color: #f8fafc; border-radius: 999px; padding: 4px 9px; font-size: 11px;
  }}
</style>
</head>
<body>
  <div class="hud-root">
    <div class="model-stage" onclick="document.getElementById('bottomDock').classList.toggle('open')">
      <iframe id="avatarFrame" src="/avatar-2d/Elora.html?transparent=1" allowtransparency="true" title="Elora 2D"></iframe>
    </div>
    <div class="bottom-dock" id="bottomDock">
      <div class="dock-row">
        <span class="status-pill"><span class="dot"></span><span id="stateText">Elora · idle</span></span>
        <div>
          <button type="button" id="liveBtn" class="pill primary" onclick="toggleLive()">Live</button>
          <button type="button" id="muteBtn" class="pill" onclick="toggleMute()">Mute</button>
        </div>
      </div>
      <form class="ask-form" onsubmit="sendAsk(event)">
        <input id="askInput" placeholder="Ask Elora..." />
        <button type="submit" class="pill primary">Ask</button>
      </form>
    </div>
  </div>
<script>
  let agentState = "idle", muted = false, clientId = "hud-" + Math.random().toString(36).slice(2, 9);
  async function postJson(p, b) {{
    return (await fetch(p, {{ method: "POST", headers: {{ "Content-Type": "application/json" }}, body: JSON.stringify(b || {{}}) }})).json();
  }}
  async function toggleLive() {{ await postJson(agentState !== "idle" ? "/api/session/stop" : "/api/session/start", {{ clientId }}); }}
  async function toggleMute() {{ await postJson("/api/session/mute", {{}}); }}
  async function sendAsk(ev) {{
    ev.preventDefault();
    const i = document.getElementById("askInput"), t = (i.value || "").trim();
    if (!t) return; i.value = ""; await postJson("/api/chat", {{ text: t }});
  }}
  function connectWs() {{
    const ws = new WebSocket("ws://127.0.0.1:{ws_port}");
    ws.onmessage = (e) => {{
      if (typeof e.data !== "string") return;
      try {{
        const m = JSON.parse(e.data);
        const f = document.getElementById("avatarFrame");
        const api = f && f.contentWindow && f.contentWindow.eloraAvatar;
        if (m.type === "state" || m.type === "snapshot") {{
          const s = m.snapshot || m;
          agentState = s.state || "idle";
          muted = Boolean(s.muted);
          document.getElementById("stateText").textContent = "Elora · " + agentState;
          api && api.setMode(agentState === "speaking" ? "talk" : agentState === "idle" ? "idle" : "listen");
        }} else if (m.type === "amplitude" && api && agentState === "speaking") {{
          api.setMouth(Math.min(1, Number(m.speaker || 0) * 1.8));
        }}
      }} catch {{}}
    }};
    ws.onclose = () => setTimeout(connectWs, 1500);
  }}
  connectWs();
</script>
</body>
</html>
"""


class DesktopHudController:
    """Manages native transparent 2D Elora Avatar Desktop HUD widget."""

    def __init__(
        self,
        http_port: int = 8765,
        inp_path: Optional[str] = None,
        on_toggle_live: Optional[Callable[[], Any]] = None,
        on_toggle_mute: Optional[Callable[[], Any]] = None,
        on_ask: Optional[Callable[[str], Any]] = None,
    ):
        self.http_port = http_port
        self.inp_path = inp_path or os.path.join(os.path.dirname(os.path.abspath(__file__)), "avatar-2d", "Elora.inp")
        self._on_toggle_live = on_toggle_live
        self._on_toggle_mute = on_toggle_mute
        self._on_ask = on_ask

        self._lock = threading.Lock()
        self._thread: Optional[threading.Thread] = None
        self._cmd_q: "queue.Queue[str]" = queue.Queue()
        self._visible = False
        self._shutdown = False
        self._state = "idle"
        self._muted = False
        self._mic_amp = 0.0
        self._speaker_amp = 0.0
        self._active_workers = 0
        self._renderer: Optional[EloraPuppetRenderer] = None

    @staticmethod
    def is_disabled() -> bool:
        return os.environ.get("ROSE_DISABLE_DESKTOP_HUD", "").strip().lower() in ("1", "true", "yes")

    def is_open(self) -> bool:
        with self._lock:
            return bool(self._visible)

    def update_live_state(
        self,
        state: Optional[str] = None,
        muted: Optional[bool] = None,
        mic_amp: Optional[float] = None,
        speaker_amp: Optional[float] = None,
        active_workers: Optional[int] = None,
    ) -> None:
        if state is not None:
            self._state = str(state)
        if muted is not None:
            self._muted = bool(muted)
        if mic_amp is not None:
            self._mic_amp = float(mic_amp)
        if speaker_amp is not None:
            self._speaker_amp = float(speaker_amp)
        if active_workers is not None:
            self._active_workers = int(active_workers)

    def _ensure_ui_thread(self) -> bool:
        if os.name != "nt":
            return False
        with self._lock:
            if self._shutdown:
                return False
            if self._thread is not None and self._thread.is_alive():
                return True
            t = threading.Thread(target=self._ui_loop, daemon=True, name="RoseDesktopHudTk")
            self._thread = t
            t.start()
            return True

    def _dispatch_action(self, fn: Optional[Callable[..., Any]], *args: Any) -> None:
        if fn is None:
            return
        threading.Thread(target=fn, args=args, daemon=True, name="RoseHudAction").start()

    def _ui_loop(self) -> None:
        try:
            import tkinter as tk

            renderer = EloraPuppetRenderer(self.inp_path, width=196, height=180)
            self._renderer = renderer

            root = tk.Tk()
            root.title("Elora 2D HUD")
            root.overrideredirect(True)
            root.wm_attributes("-topmost", True)
            root.configure(bg=_TRANSPARENT_KEY)
            try:
                root.wm_attributes("-transparentcolor", _TRANSPARENT_KEY)
            except Exception:
                pass

            sw = root.winfo_screenwidth()
            sh = root.winfo_screenheight()
            root.geometry(f"+{max(40, sw - 250)}+{max(40, sh - 310)}")

            wrap = tk.Frame(root, bg=_TRANSPARENT_KEY)
            wrap.pack()

            avatar_lbl = tk.Label(wrap, bg=_TRANSPARENT_KEY, bd=0, cursor="hand2")
            avatar_lbl.pack()

            # Options dock stacked cleanly BELOW Elora (hidden until left click!)
            dock_visible = [False]
            dock = tk.Frame(
                wrap,
                bg="#0f1524",
                highlightbackground="#38bdf8",
                highlightthickness=1,
                padx=8,
                pady=6,
            )

            top_row = tk.Frame(dock, bg="#0f1524")
            top_row.pack(fill="x", pady=(0, 5))
            status_lbl = tk.Label(
                top_row,
                text="● Voice OFF",
                fg="#bae6fd",
                bg="#0f1524",
                font=("Segoe UI", 8.5, "bold"),
                cursor="fleur",
            )
            status_lbl.pack(side="left", padx=(0, 6))

            live_btn = tk.Button(
                top_row,
                text="Voice ON",
                command=lambda: self._dispatch_action(self._on_toggle_live),
                bg="#0284c7",
                fg="#fff",
                bd=0,
                padx=7,
                pady=2,
                font=("Segoe UI", 8, "bold"),
                cursor="hand2",
            )
            live_btn.pack(side="left", padx=2)

            mute_btn = tk.Button(
                top_row,
                text="Mute",
                command=lambda: self._dispatch_action(self._on_toggle_mute),
                bg="#1e293b",
                fg="#e2e8f0",
                bd=0,
                padx=6,
                pady=2,
                font=("Segoe UI", 8),
                cursor="hand2",
            )
            mute_btn.pack(side="left", padx=2)

            def toggle_helpers() -> None:
                renderer.trigger_helpers(not renderer.show_helpers)

            tk.Button(
                top_row,
                text="★",
                command=toggle_helpers,
                bg="#1e293b",
                fg="#fde047",
                bd=0,
                padx=6,
                pady=2,
                font=("Segoe UI", 8),
                cursor="hand2",
            ).pack(side="left", padx=2)

            tk.Button(
                top_row,
                text="↗",
                command=lambda: webbrowser.open(f"http://127.0.0.1:{self.http_port}/"),
                bg="#1e293b",
                fg="#93c5fd",
                bd=0,
                padx=5,
                pady=2,
                font=("Segoe UI", 8),
                cursor="hand2",
            ).pack(side="left", padx=2)

            def hide_hud() -> None:
                with self._lock:
                    self._visible = False
                root.withdraw()

            tk.Button(
                top_row,
                text="×",
                command=hide_hud,
                bg="#be123c",
                fg="#fff",
                bd=0,
                padx=6,
                pady=2,
                font=("Segoe UI", 8, "bold"),
                cursor="hand2",
            ).pack(side="right", padx=(3, 0))

            ask_row = tk.Frame(dock, bg="#0f1524")
            ask_row.pack(fill="x")
            ask_entry = tk.Entry(
                ask_row,
                bg="#090d18",
                fg="#f8fafc",
                insertbackground="#38bdf8",
                relief="flat",
                width=22,
                font=("Segoe UI", 9),
            )
            ask_entry.pack(side="left", fill="x", expand=True, padx=(0, 5), ipady=3)

            def submit_ask(_ev=None) -> None:
                txt = ask_entry.get().strip()
                if not txt:
                    return
                ask_entry.delete(0, tk.END)
                self._dispatch_action(self._on_ask, txt)

            ask_entry.bind("<Return>", submit_ask)
            tk.Button(
                ask_row,
                text="Ask",
                command=submit_ask,
                bg="#0284c7",
                fg="#fff",
                bd=0,
                padx=8,
                pady=2,
                font=("Segoe UI", 8, "bold"),
                cursor="hand2",
            ).pack(side="left")

            def toggle_options(_ev=None) -> None:
                dock_visible[0] = not dock_visible[0]
                if dock_visible[0]:
                    dock.pack(pady=(2, 0))
                else:
                    dock.pack_forget()

            drag_state = {"rx": 0, "ry": 0, "wx": 0, "wy": 0, "moved": False}

            def start_right_drag(evt) -> None:
                drag_state["rx"] = evt.x_root
                drag_state["ry"] = evt.y_root
                drag_state["wx"] = root.winfo_x()
                drag_state["wy"] = root.winfo_y()
                drag_state["moved"] = False

            def do_right_drag(evt) -> None:
                nx = drag_state["wx"] + (evt.x_root - drag_state["rx"])
                ny = drag_state["wy"] + (evt.y_root - drag_state["ry"])
                drag_state["moved"] = True
                root.geometry(f"+{nx}+{ny}")

            avatar_lbl.bind("<Button-1>", toggle_options)
            avatar_lbl.bind("<ButtonPress-3>", start_right_drag)
            avatar_lbl.bind("<B3-Motion>", do_right_drag)
            status_lbl.bind("<ButtonPress-3>", start_right_drag)
            status_lbl.bind("<B3-Motion>", do_right_drag)

            photo_holder = {"img": None}

            def tick() -> None:
                while not self._cmd_q.empty():
                    cmd = self._cmd_q.get_nowait()
                    if cmd == "quit":
                        root.destroy()
                        return
                    if cmd == "show":
                        root.deiconify()
                        root.wm_attributes("-topmost", True)
                    elif cmd == "hide":
                        root.withdraw()

                if self._visible:
                    st = self._state
                    renderer.mode = (
                        "talk" if st == "speaking"
                        else ("listen" if st in ("listening", "connecting", "acting") else "idle")
                    )
                    renderer.mouth = min(1.0, max(0.08, self._speaker_amp * 1.8)) if st == "speaking" else None
                    if self._active_workers > 0 and not renderer.show_helpers:
                        renderer.trigger_helpers(True)

                    frame_img = renderer.render_colorkey_rgb()
                    tk_img = ImageTk.PhotoImage(frame_img)
                    photo_holder["img"] = tk_img
                    avatar_lbl.configure(image=tk_img)

                    is_live = st not in ("idle", "error")
                    if self._active_workers > 0:
                        st_txt = f"● {self._active_workers} agents"
                    elif is_live:
                        mic_pct = 0 if self._muted else min(100, int(round(self._mic_amp * 100)))
                        st_txt = f"● {st} · {mic_pct}%" if st != "connecting" else "● connecting..."
                    else:
                        st_txt = "● Voice OFF"
                    status_lbl.configure(
                        text=st_txt,
                        fg="#34d399" if st == "speaking" else ("#38bdf8" if is_live else "#94a3b8"),
                    )
                    live_btn.configure(
                        text="Voice OFF" if is_live else "Voice ON",
                        bg="#059669" if is_live else "#0284c7",
                    )
                    dock.configure(
                        highlightbackground="#34d399" if st == "speaking" else ("#38bdf8" if is_live else "#475569")
                    )
                    mute_btn.configure(text="Unmute" if self._muted else "Mute")

                root.after(42 if self._visible else 150, tick)

            if not self._visible:
                root.withdraw()
            tick()
            root.mainloop()
        except Exception as exc:
            logger.debug("Desktop HUD Tk loop stopped: %s", exc)

    def show(self) -> Dict[str, Any]:
        url = f"http://127.0.0.1:{self.http_port}/desktop-hud"
        if self.is_disabled():
            return {"ok": True, "disabled": True, "open": False, "url": url}
        with self._lock:
            self._visible = True
        if self._ensure_ui_thread():
            self._cmd_q.put("show")
            return {"ok": True, "open": True, "url": url}
        return {"ok": False, "error": "Native desktop HUD requires Windows GUI.", "url": url}

    def close(self) -> Dict[str, Any]:
        with self._lock:
            self._visible = False
        if self._thread is not None and self._thread.is_alive():
            self._cmd_q.put("hide")
        return {"ok": True, "open": False}

    def shutdown(self) -> None:
        with self._lock:
            self._shutdown = True
            self._visible = False
        if self._thread is not None and self._thread.is_alive():
            self._cmd_q.put("quit")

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
