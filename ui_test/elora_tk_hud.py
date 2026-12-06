"""Native Win32 transparent 2D Elora Avatar widget using Elora.inp + PIL + Tkinter.

Features:
- 100% truly transparent background via Win32 -transparentcolor (#010203)
- Top: pure animated 2D Elora puppet (breath, wings, blink, voice lip-sync, helpers)
- Left-click on Elora: toggles sleek floating option bar below her (Live, Mute, Helpers, Ask)
- Right-click hold & drag anywhere on Elora: moves her smoothly across screen
"""
import io
import json
import math
import os
import struct
import sys
import time
import tkinter as tk
from typing import Any, Dict, List, Optional, Tuple
from PIL import Image, ImageTk

_TRANSPARENT_KEY = "#010203"
_TRANSPARENT_RGB = (1, 2, 3)


def _clamp(v: float, lo: float = 0.0, hi: float = 1.0) -> float:
    return lo if v < lo else (hi if v > hi else v)


def _smooth(t: float) -> float:
    return t * t * (3.0 - 2.0 * t)


def load_elora_inp(inp_path: str) -> Tuple[Dict[str, Any], List[Image.Image]]:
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
        off += 5  # 4-byte length + 1-byte type tag
        img = Image.open(io.BytesIO(data[off : off + tlen])).convert("RGBA")
        atlas.append(img)
        off += tlen
    return puppet, atlas


class EloraPuppetRenderer:
    """Renders animated frames of Elora.inp at target size with transparent alpha."""

    def __init__(self, inp_path: str, width: int = 210, height: int = 195):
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
                "mat": (1.0, 0.0, 0.0, 1.0, 0.0, 0.0),  # (a, b, c, d, e, f)
            }
            self.tree.append(ref)
            self.by_id[node["uuid"]] = ref
            if node.get("type") == "Part":
                self.parts.append(ref)
            for child in node.get("children") or []:
                visit(child, ref)

        visit(self.puppet["nodes"], None)
        # Draw back-to-front matching JS b.zsort - a.zsort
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

        self.mode = "idle"  # idle | listen | talk | nap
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
            # Forward map texture (px, py) -> mesh (vx + px*sx_tex, vy + py*sy_tex) -> screen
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
        """Flatten onto #010203 with clean hard edge threshold so Win32 colorkey shows zero halo."""
        rgba = self.render_rgba()
        bg = Image.new("RGB", rgba.size, _TRANSPARENT_RGB)
        alpha = rgba.getchannel("A")
        hard_mask = alpha.point(lambda a: 255 if a >= 90 else 0)
        bg.paste(rgba.convert("RGB"), (0, 0), hard_mask)
        return bg


def main() -> None:
    repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    inp_path = os.path.join(repo_root, "avatar-2d", "Elora.inp")

    if "--shot" in sys.argv:
        idx = sys.argv.index("--shot")
        out_path = sys.argv[idx + 1] if idx + 1 < len(sys.argv) else "ui_test/tk_frame.png"
        renderer = EloraPuppetRenderer(inp_path, width=210, height=195)
        renderer.render_rgba().save(out_path)
        print(f"TK_SHOT_SAVED {out_path}")
        return

    renderer = EloraPuppetRenderer(inp_path, width=210, height=195)
    root = tk.Tk()
    root.title("Elora 2D Transparent Test")
    root.overrideredirect(True)
    root.wm_attributes("-topmost", True)
    root.configure(bg=_TRANSPARENT_KEY)
    try:
        root.wm_attributes("-transparentcolor", _TRANSPARENT_KEY)
    except Exception:
        pass

    sw = root.winfo_screenwidth()
    sh = root.winfo_screenheight()
    root.geometry(f"+{sw - 290}+{sh - 340}")

    wrap = tk.Frame(root, bg=_TRANSPARENT_KEY)
    wrap.pack()

    lbl = tk.Label(wrap, bg=_TRANSPARENT_KEY, bd=0, cursor="hand2")
    lbl.pack()

    # Options dock below (hidden until left click!)
    dock_visible = [False]
    dock = tk.Frame(wrap, bg="#0f1524", highlightbackground="#38bdf8", highlightthickness=1, padx=8, pady=6)

    top_row = tk.Frame(dock, bg="#0f1524")
    top_row.pack(fill="x", pady=(0, 5))
    status_lbl = tk.Label(top_row, text="● Elora · idle", fg="#bae6fd", bg="#0f1524", font=("Segoe UI", 9, "bold"))
    status_lbl.pack(side="left", padx=(0, 8))

    def toggle_helpers():
        renderer.show_helpers = not renderer.show_helpers
        renderer._birth = time.perf_counter() - renderer._t0

    tk.Button(top_row, text="Helpers", command=toggle_helpers, bg="#1e293b", fg="#e2e8f0", bd=0, padx=7, pady=2, font=("Segoe UI", 8)).pack(side="left", padx=2)
    tk.Button(top_row, text="×", command=root.destroy, bg="#be123c", fg="#fff", bd=0, padx=6, pady=2, font=("Segoe UI", 8, "bold")).pack(side="right")

    ask_row = tk.Frame(dock, bg="#0f1524")
    ask_row.pack(fill="x")
    entry = tk.Entry(ask_row, bg="#090d18", fg="#f8fafc", insertbackground="#38bdf8", relief="flat", width=22, font=("Segoe UI", 9))
    entry.pack(side="left", padx=(0, 5), ipady=3)
    tk.Button(ask_row, text="Ask", bg="#0284c7", fg="#fff", bd=0, padx=8, pady=2, font=("Segoe UI", 8, "bold")).pack(side="left")

    def toggle_options(_evt=None):
        dock_visible[0] = not dock_visible[0]
        if dock_visible[0]:
            dock.pack(pady=(2, 0))
        else:
            dock.pack_forget()

    drag_state = {"rx": 0, "ry": 0, "wx": 0, "wy": 0}

    def start_right_drag(evt):
        drag_state["rx"] = evt.x_root
        drag_state["ry"] = evt.y_root
        drag_state["wx"] = root.winfo_x()
        drag_state["wy"] = root.winfo_y()

    def do_right_drag(evt):
        nx = drag_state["wx"] + (evt.x_root - drag_state["rx"])
        ny = drag_state["wy"] + (evt.y_root - drag_state["ry"])
        root.geometry(f"+{nx}+{ny}")

    lbl.bind("<Button-1>", toggle_options)
    lbl.bind("<ButtonPress-3>", start_right_drag)
    lbl.bind("<B3-Motion>", do_right_drag)

    photo_holder = {"img": None}

    def tick():
        frame_img = renderer.render_colorkey_rgb()
        tk_img = ImageTk.PhotoImage(frame_img)
        photo_holder["img"] = tk_img
        lbl.configure(image=tk_img)
        root.after(42, tick)

    tick()
    root.mainloop()


if __name__ == "__main__":
    main()
