"""Non-blocking, click-through Windows overlay highlighting desktop automation clicks."""
import ctypes
import logging
import os
import queue
import threading
from typing import Callable, Optional, Tuple

logger = logging.getLogger("rose.click_overlay")

_TRANSPARENT_KEY = "#010203"
_GWL_EXSTYLE = -20
_WS_EX_LAYERED = 0x00080000
_WS_EX_TRANSPARENT = 0x00000020
_WS_EX_TOPMOST = 0x00000008
_WS_EX_TOOLWINDOW = 0x00000080
_WS_EX_NOACTIVATE = 0x08000000
_HWND_TOPMOST = -1
_SWP_NOACTIVATE = 0x0010
_SWP_SHOWWINDOW = 0x0040


def _apply_click_through_exstyle(hwnd: int) -> None:
    try:
        u32 = ctypes.windll.user32
        ex = u32.GetWindowLongW(hwnd, _GWL_EXSTYLE)
        ex |= _WS_EX_LAYERED | _WS_EX_TRANSPARENT | _WS_EX_TOPMOST | _WS_EX_TOOLWINDOW | _WS_EX_NOACTIVATE
        u32.SetWindowLongW(hwnd, _GWL_EXSTYLE, ex)
    except Exception:
        pass


def _show_window_noactivate(hwnd: int, left: int, top: int, width: int, height: int) -> None:
    """Position and show an overlay window WITHOUT ever stealing keyboard/foreground focus."""
    try:
        _apply_click_through_exstyle(hwnd)
        u32 = ctypes.windll.user32
        u32.SetWindowPos(
            hwnd,
            _HWND_TOPMOST,
            int(left),
            int(top),
            int(width),
            int(height),
            _SWP_NOACTIVATE | _SWP_SHOWWINDOW,
        )
    except Exception:
        pass


class ClickHighlightOverlay:
    """Flashes an animated click-through neon target ring at (x, y) without stealing focus."""

    def __init__(
        self,
        enabled_getter: Optional[Callable[[], bool]] = None,
        enabled: Optional[bool] = None,
    ):
        if enabled is not None:
            self._enabled_getter = lambda: bool(enabled)
        elif enabled_getter is not None:
            self._enabled_getter = enabled_getter
        else:
            self._enabled_getter = lambda: True

        self._queue: "queue.Queue[Optional[Tuple[int, int, str, str, int]]]" = queue.Queue(maxsize=32)
        self._thread: Optional[threading.Thread] = None
        self._lock = threading.Lock()
        self._closed = False
        self._dispatched_count = 0

    def is_enabled(self) -> bool:
        if os.environ.get("ROSE_DISABLE_CLICK_OVERLAY", "").strip() in ("1", "true", "yes"):
            return False
        if self._closed:
            return False
        try:
            return bool(self._enabled_getter())
        except Exception:
            return True

    def _ensure_thread(self) -> bool:
        if os.name != "nt":
            return False
        with self._lock:
            if self._closed:
                return False
            if self._thread is not None and self._thread.is_alive():
                return True
            t = threading.Thread(target=self._ui_loop, daemon=True, name="RoseClickOverlay")
            self._thread = t
            t.start()
            return True

    def show_click(
        self,
        x: int,
        y: int,
        label: str = "",
        button: str = "left",
        duration_ms: int = 680,
    ) -> bool:
        """Queue a non-blocking click flash around screen coordinates (x, y)."""
        if not self.is_enabled():
            return False
        self._dispatched_count += 1
        if not self._ensure_thread():
            return False
        clean_label = (label or "").strip()[:36]
        try:
            self._queue.put_nowait((int(x), int(y), clean_label, (button or "left").lower(), max(250, min(1800, int(duration_ms)))))
            return True
        except queue.Full:
            return False

    def close(self) -> None:
        self._closed = True
        try:
            self._queue.put_nowait(None)
        except Exception:
            pass

    @staticmethod
    def _apply_click_through(hwnd: int) -> None:
        _apply_click_through_exstyle(hwnd)

    def _ui_loop(self) -> None:
        try:
            import tkinter as tk
        except Exception as exc:
            logger.debug("Click overlay tkinter unavailable: %s", exc)
            return

        try:
            root = tk.Tk()
            root.withdraw()
            root.overrideredirect(True)
            root.attributes("-topmost", True)
            root.configure(bg=_TRANSPARENT_KEY)
            root.attributes("-transparentcolor", _TRANSPARENT_KEY)

            win_w, win_h = 260, 124
            canvas = tk.Canvas(
                root,
                width=win_w,
                height=win_h,
                bg=_TRANSPARENT_KEY,
                highlightthickness=0,
                bd=0,
            )
            canvas.pack(fill="both", expand=True)
            root.update_idletasks()
            self._apply_click_through(root.winfo_id())
        except Exception as exc:
            logger.debug("Click overlay init failed: %s", exc)
            return

        anim_state = {"after_id": None}

        def render_flash(x: int, y: int, label: str, button: str, duration_ms: int) -> None:
            if anim_state["after_id"] is not None:
                try:
                    root.after_cancel(anim_state["after_id"])
                except Exception:
                    pass
                anim_state["after_id"] = None

            cx = 62
            cy = 62
            left = max(0, int(x - cx))
            top = max(0, int(y - cy))
            root.geometry(f"{win_w}x{win_h}+{left}+{top}")
            root.update_idletasks()
            _show_window_noactivate(root.winfo_id(), left, top, win_w, win_h)

            primary = "#fb7185" if button == "right" else "#38bdf8"
            secondary = "#f43f5e" if button == "right" else "#a78bfa"
            steps = max(8, duration_ms // 36)

            def step(frame: int) -> None:
                if self._closed or frame > steps:
                    try:
                        canvas.delete("all")
                        root.withdraw()
                    except Exception:
                        pass
                    anim_state["after_id"] = None
                    return

                t = frame / float(steps)
                r_outer = 12 + int(t * 34)
                r_inner = max(5, 16 - int(t * 9))
                canvas.delete("all")

                # Outer expanding neon ring
                canvas.create_oval(
                    cx - r_outer,
                    cy - r_outer,
                    cx + r_outer,
                    cy + r_outer,
                    outline=primary,
                    width=3 if frame < steps * 0.6 else 2,
                )
                # Inner pulsing core ring + center dot
                canvas.create_oval(
                    cx - r_inner,
                    cy - r_inner,
                    cx + r_inner,
                    cy + r_inner,
                    outline=secondary,
                    width=2,
                )
                canvas.create_oval(cx - 3, cy - 3, cx + 3, cy + 3, fill="#f8fafc", outline="")

                # Crosshair ticks
                tick = 7
                canvas.create_line(cx - r_outer - tick, cy, cx - r_outer + 2, cy, fill=primary, width=2)
                canvas.create_line(cx + r_outer - 2, cy, cx + r_outer + tick, cy, fill=primary, width=2)
                canvas.create_line(cx, cy - r_outer - tick, cx, cy - r_outer + 2, fill=primary, width=2)
                canvas.create_line(cx, cy + r_outer - 2, cx, cy + r_outer + tick, fill=primary, width=2)

                if label:
                    bx1, by1, bx2, by2 = 104, 46, win_w - 6, 78
                    canvas.create_rectangle(bx1, by1, bx2, by2, fill="#11131a", outline=primary, width=1)
                    canvas.create_text(
                        bx1 + 8,
                        (by1 + by2) // 2,
                        anchor="w",
                        text=label[:24],
                        fill="#f8fafc",
                        font=("Segoe UI", 9, "bold"),
                    )

                anim_state["after_id"] = root.after(36, lambda: step(frame + 1))

            step(0)

        def poll() -> None:
            if self._closed:
                try:
                    root.destroy()
                except Exception:
                    pass
                return
            try:
                latest = None
                while True:
                    item = self._queue.get_nowait()
                    if item is None:
                        self._closed = True
                        root.destroy()
                        return
                    latest = item
                # Never reached normally because queue.Empty breaks below
            except queue.Empty:
                if latest is not None:
                    render_flash(*latest)
            except Exception:
                pass
            root.after(25, poll)

        root.after(25, poll)
        try:
            root.mainloop()
        except Exception:
            pass


class AgentControlBanner:
    """Click-through non-focus-stealing badge shown on Chrome when Rose is actively automating it."""

    def __init__(
        self,
        enabled_getter: Optional[Callable[[], bool]] = None,
        enabled: Optional[bool] = None,
    ):
        if enabled is not None:
            self._enabled_getter = lambda: bool(enabled)
        elif enabled_getter is not None:
            self._enabled_getter = enabled_getter
        else:
            self._enabled_getter = lambda: True

        self._queue: "queue.Queue[Optional[Tuple[str, Optional[Tuple[int, int, int, int]], str, int]]]" = queue.Queue(maxsize=16)
        self._thread: Optional[threading.Thread] = None
        self._lock = threading.Lock()
        self._closed = False
        self._visible = False

    def is_enabled(self) -> bool:
        if os.environ.get("ROSE_DISABLE_CLICK_OVERLAY", "").strip() in ("1", "true", "yes"):
            return False
        if self._closed:
            return False
        try:
            return bool(self._enabled_getter())
        except Exception:
            return True

    def _ensure_thread(self) -> bool:
        if os.name != "nt":
            return False
        with self._lock:
            if self._closed:
                return False
            if self._thread is not None and self._thread.is_alive():
                return True
            t = threading.Thread(target=self._ui_loop, daemon=True, name="RoseAgentBanner")
            self._thread = t
            t.start()
            return True

    def show(
        self,
        bounds: Optional[Tuple[int, int, int, int]] = None,
        label: str = "Controlled by Agent",
        duration_ms: int = 15000,
    ) -> bool:
        if not self.is_enabled():
            return False
        self._visible = True
        if not self._ensure_thread():
            return False
        try:
            self._queue.put_nowait(("show", bounds, (label or "Controlled by Agent").strip()[:40], max(2000, min(60000, int(duration_ms)))))
            return True
        except queue.Full:
            return False

    def hide(self) -> bool:
        self._visible = False
        if self._closed or self._thread is None:
            return False
        try:
            self._queue.put_nowait(("hide", None, "", 0))
            return True
        except queue.Full:
            return False

    def close(self) -> None:
        self._closed = True
        self._visible = False
        try:
            self._queue.put_nowait(None)
        except Exception:
            pass

    def _ui_loop(self) -> None:
        try:
            import tkinter as tk
        except Exception:
            return

        try:
            root = tk.Tk()
            root.withdraw()
            root.overrideredirect(True)
            root.attributes("-topmost", True)
            root.configure(bg=_TRANSPARENT_KEY)
            root.attributes("-transparentcolor", _TRANSPARENT_KEY)

            win_w, win_h = 224, 34
            canvas = tk.Canvas(
                root,
                width=win_w,
                height=win_h,
                bg=_TRANSPARENT_KEY,
                highlightthickness=0,
                bd=0,
            )
            canvas.pack(fill="both", expand=True)
            root.update_idletasks()
            _apply_click_through_exstyle(root.winfo_id())
        except Exception:
            return

        hide_state = {"after_id": None}

        def do_hide() -> None:
            if hide_state["after_id"] is not None:
                try:
                    root.after_cancel(hide_state["after_id"])
                except Exception:
                    pass
                hide_state["after_id"] = None
            try:
                canvas.delete("all")
                root.withdraw()
            except Exception:
                pass
            self._visible = False

        def do_show(bounds: Optional[Tuple[int, int, int, int]], label: str, duration_ms: int) -> None:
            if hide_state["after_id"] is not None:
                try:
                    root.after_cancel(hide_state["after_id"])
                except Exception:
                    pass
                hide_state["after_id"] = None

            if bounds is not None and (bounds[2] - bounds[0]) >= win_w:
                left = max(0, int((bounds[0] + bounds[2] - win_w) // 2))
                top = max(0, int(bounds[1] + 6))
            else:
                sw = root.winfo_screenwidth()
                left = max(0, (sw - win_w) // 2)
                top = 8

            canvas.delete("all")
            canvas.create_rectangle(2, 2, win_w - 2, win_h - 2, fill="#0b1220", outline="#22d3ee", width=2)
            canvas.create_oval(14, 12, 24, 22, fill="#34d399", outline="")
            canvas.create_text(
                32,
                win_h // 2,
                anchor="w",
                text=label,
                fill="#ecfeff",
                font=("Segoe UI", 9, "bold"),
            )
            root.geometry(f"{win_w}x{win_h}+{left}+{top}")
            root.update_idletasks()
            _show_window_noactivate(root.winfo_id(), left, top, win_w, win_h)
            hide_state["after_id"] = root.after(duration_ms, do_hide)

        def poll() -> None:
            if self._closed:
                try:
                    root.destroy()
                except Exception:
                    pass
                return
            try:
                latest = None
                while True:
                    item = self._queue.get_nowait()
                    if item is None:
                        self._closed = True
                        root.destroy()
                        return
                    latest = item
            except queue.Empty:
                if latest is not None:
                    cmd, bounds, label, duration_ms = latest
                    if cmd == "hide":
                        do_hide()
                    elif cmd == "show":
                        do_show(bounds, label, duration_ms)
            except Exception:
                pass
            root.after(40, poll)

        root.after(40, poll)
        try:
            root.mainloop()
        except Exception:
            pass
