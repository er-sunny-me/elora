"""Watch-Me-Once desktop Macro Recorder with event coalescing, redaction, and Cron promotion."""
import ctypes
import json
import logging
import os
import re
import threading
import time
import uuid
from typing import Any, Callable, Dict, List, Optional

logger = logging.getLogger("rose.macro")

_SENSITIVE_WINDOW_RE = re.compile(
    r"(vault|password|passkey|keepass|1password|bitwarden|lastpass|bank|checkout|credit\s*card|sign\s*in|log\s*in|\.env)",
    re.IGNORECASE,
)

_MODIFIER_ALIASES = {
    "ctrl_l": "ctrl",
    "ctrl_r": "ctrl",
    "ctrl": "ctrl",
    "alt_l": "alt",
    "alt_r": "alt",
    "alt_gr": "alt",
    "alt": "alt",
    "shift": "shift",
    "shift_l": "shift",
    "shift_r": "shift",
    "cmd": "win",
    "cmd_l": "win",
    "cmd_r": "win",
}

_SPECIAL_KEY_MAP = {
    "enter": "enter",
    "return": "enter",
    "tab": "tab",
    "esc": "escape",
    "escape": "escape",
    "space": "space",
    "backspace": "backspace",
    "delete": "delete",
    "up": "up",
    "down": "down",
    "left": "left",
    "right": "right",
}


def _safe_id(raw: str) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9_-]+", "_", (raw or "").strip().lower()).strip("_")
    return cleaned[:48] or f"macro_{uuid.uuid4().hex[:8]}"


def _get_foreground_title() -> str:
    if os.name != "nt":
        return ""
    try:
        user32 = ctypes.windll.user32
        hwnd = user32.GetForegroundWindow()
        if not hwnd:
            return ""
        length = user32.GetWindowTextLengthW(hwnd)
        if length <= 0:
            return ""
        buf = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(hwnd, buf, length + 1)
        return str(buf.value or "").strip()
    except Exception:
        return ""


def is_sensitive_window(title: str) -> bool:
    return bool(_SENSITIVE_WINDOW_RE.search(title or ""))


def coalesce_events(raw_events: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Collapse raw mouse/keyboard events into clean, human-readable replay steps."""
    steps: List[Dict[str, Any]] = []
    text_buf: List[str] = []
    text_window = ""
    text_delay_ms = 0
    last_ts = None

    def flush_text() -> None:
        nonlocal text_buf, text_window, text_delay_ms
        if text_buf:
            steps.append(
                {
                    "kind": "type_text",
                    "text": "".join(text_buf),
                    "windowTitle": text_window,
                    "delayMs": min(text_delay_ms, 3000),
                }
            )
            text_buf = []
            text_window = ""
            text_delay_ms = 0

    for ev in raw_events or []:
        if not isinstance(ev, dict):
            continue
        kind = str(ev.get("kind") or "").lower()
        ts = float(ev.get("ts") or 0.0)
        delay_ms = int(max(0.0, (ts - last_ts) * 1000)) if (last_ts is not None and ts >= last_ts) else int(ev.get("delayMs") or 120)
        last_ts = ts if ts > 0 else last_ts
        win = str(ev.get("windowTitle") or "").strip()

        if is_sensitive_window(win) and kind in ("char", "text", "type_text", "key"):
            flush_text()
            if not steps or steps[-1].get("kind") != "redacted":
                steps.append({"kind": "redacted", "reason": "Sensitive window skipped", "windowTitle": win, "delayMs": 0})
            continue

        if kind in ("char", "text") and ev.get("char"):
            ch = str(ev["char"])
            if text_buf and (win != text_window or delay_ms > 2000):
                flush_text()
            if not text_buf:
                text_window = win
                text_delay_ms = min(delay_ms, 3000)
            text_buf.append(ch)
            continue

        flush_text()

        if kind == "type_text" and ev.get("text"):
            steps.append(
                {
                    "kind": "type_text",
                    "text": str(ev["text"]),
                    "windowTitle": win,
                    "delayMs": min(delay_ms, 3000),
                }
            )
        elif kind == "click":
            steps.append(
                {
                    "kind": "click",
                    "x": int(ev.get("x", 0)),
                    "y": int(ev.get("y", 0)),
                    "button": str(ev.get("button") or "left").lower(),
                    "clicks": 2 if bool(ev.get("doubleClick")) else 1,
                    "windowTitle": win,
                    "delayMs": min(max(delay_ms, 120), 3000),
                }
            )
        elif kind == "hotkey":
            keys = str(ev.get("keys") or "").strip().lower()
            if keys:
                steps.append({"kind": "hotkey", "keys": keys, "windowTitle": win, "delayMs": min(delay_ms, 3000)})
        elif kind == "key":
            k = _SPECIAL_KEY_MAP.get(str(ev.get("key") or "").lower())
            if k:
                steps.append({"kind": "hotkey", "keys": k, "windowTitle": win, "delayMs": min(delay_ms, 3000)})
        elif kind == "open_url" and ev.get("url"):
            steps.append({"kind": "open_url", "url": str(ev["url"]), "windowTitle": win, "delayMs": min(delay_ms, 3000)})

    flush_text()
    return [s for s in steps if s.get("kind") != "redacted"]


class MacroRecorder:
    """Records Watch-Me-Once desktop workflows, stores JSON skills, replays, and schedules via Cron."""

    def __init__(
        self,
        macros_dir: Optional[str] = None,
        controller: Any = None,
        on_change: Optional[Callable[[], None]] = None,
    ):
        if macros_dir:
            self.macros_dir = macros_dir
        else:
            from src.core.workspace_manager import get_workspace_paths

            self.macros_dir = os.path.join(get_workspace_paths()["files_dir"], "Macros")
        os.makedirs(self.macros_dir, exist_ok=True)
        self.controller = controller
        self.on_change = on_change
        self._lock = threading.RLock()
        self._recording = False
        self._active_name = ""
        self._active_desc = ""
        self._raw_events: List[Dict[str, Any]] = []
        self._pressed_mods: set = set()
        self._mouse_listener: Any = None
        self._kb_listener: Any = None
        self._started_at_ms = 0

    def _notify(self) -> None:
        if self.on_change:
            try:
                self.on_change()
            except Exception:
                pass

    def is_recording(self) -> bool:
        with self._lock:
            return self._recording

    def record_raw_event(self, ev: Dict[str, Any]) -> None:
        with self._lock:
            if not self._recording:
                return
            item = dict(ev)
            item.setdefault("ts", time.time())
            item.setdefault("windowTitle", _get_foreground_title())
            self._raw_events.append(item)

    def start_recording(self, name: str = "", description: str = "") -> Dict[str, Any]:
        with self._lock:
            if self._recording:
                return {"ok": False, "error": "Recording is already in progress."}
            self._recording = True
            self._active_name = str(name or "").strip() or f"Macro {time.strftime('%H:%M')}"
            self._active_desc = str(description or "").strip()
            self._raw_events = []
            self._pressed_mods = set()
            self._started_at_ms = int(time.time() * 1000)

            try:
                from pynput import keyboard, mouse

                def on_click(x, y, button, pressed):
                    if not pressed:
                        return
                    btn_name = getattr(button, "name", "left")
                    if btn_name not in ("left", "right", "middle"):
                        btn_name = "left"
                    self.record_raw_event({"kind": "click", "x": int(x), "y": int(y), "button": btn_name})

                def on_press(key):
                    kname = getattr(key, "name", None)
                    kchar = getattr(key, "char", None)
                    if kname and kname.lower() in _MODIFIER_ALIASES:
                        self._pressed_mods.add(_MODIFIER_ALIASES[kname.lower()])
                        return
                    if self._pressed_mods and (kchar or kname):
                        base = (kchar if kchar and ord(kchar) >= 32 else (kname or "")).lower()
                        if base and self._pressed_mods != {"shift"}:
                            combo = "+".join(sorted(self._pressed_mods) + [base])
                            self.record_raw_event({"kind": "hotkey", "keys": combo})
                            return
                    if kchar and ord(kchar) >= 32:
                        self.record_raw_event({"kind": "char", "char": kchar})
                    elif kname and kname.lower() in _SPECIAL_KEY_MAP:
                        self.record_raw_event({"kind": "key", "key": kname.lower()})

                def on_release(key):
                    kname = getattr(key, "name", None)
                    if kname and kname.lower() in _MODIFIER_ALIASES:
                        self._pressed_mods.discard(_MODIFIER_ALIASES[kname.lower()])

                self._mouse_listener = mouse.Listener(on_click=on_click)
                self._kb_listener = keyboard.Listener(on_press=on_press, on_release=on_release)
                self._mouse_listener.daemon = True
                self._kb_listener.daemon = True
                self._mouse_listener.start()
                self._kb_listener.start()
            except Exception as exc:
                logger.warning("pynput listener unavailable (%s); passive recording active", exc)

        self._notify()
        return {"ok": True, "recording": True, "name": self._active_name}

    def stop_recording(self, save: bool = True, trim_last_click: bool = True) -> Dict[str, Any]:
        with self._lock:
            if not self._recording:
                return {"ok": False, "error": "Not currently recording."}
            self._recording = False
            for lst in (self._mouse_listener, self._kb_listener):
                if lst is not None:
                    try:
                        lst.stop()
                    except Exception:
                        pass
            self._mouse_listener = None
            self._kb_listener = None

            raw = list(self._raw_events)
            # Usually the very last click is on the dashboard "Stop Recording" button itself
            if trim_last_click and raw and raw[-1].get("kind") == "click":
                last_win = str(raw[-1].get("windowTitle") or "").lower()
                if "elora" in last_win or "rose" in last_win:
                    raw = raw[:-1]
            steps = coalesce_events(raw)
            name = self._active_name
            desc = self._active_desc

        if not save:
            self._notify()
            return {"ok": True, "saved": False, "steps": steps}

        saved = self.save_macro(name=name, steps=steps, description=desc)
        self._notify()
        return {"ok": True, "saved": True, "macro": saved, "overview": self.list_macros()}

    def save_macro(
        self,
        name: str,
        steps: List[Dict[str, Any]],
        description: str = "",
        macro_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        mid = _safe_id(macro_id or name)
        now_ms = int(time.time() * 1000)
        rec = {
            "id": mid,
            "name": str(name or mid).strip() or mid,
            "description": str(description or "").strip(),
            "steps": list(steps or []),
            "stepCount": len(steps or []),
            "createdAt": now_ms,
            "updatedAt": now_ms,
        }
        path = os.path.join(self.macros_dir, f"{mid}.json")
        tmp = f"{path}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(rec, f, indent=2)
        os.replace(tmp, path)
        self._notify()
        return rec

    def get_macro(self, macro_id: str) -> Optional[Dict[str, Any]]:
        mid = _safe_id(macro_id)
        path = os.path.join(self.macros_dir, f"{mid}.json")
        if not os.path.isfile(path):
            return None
        try:
            with open(path, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return None

    def delete_macro(self, macro_id: str) -> Dict[str, Any]:
        mid = _safe_id(macro_id)
        path = os.path.join(self.macros_dir, f"{mid}.json")
        removed = False
        if os.path.isfile(path):
            os.remove(path)
            removed = True
        self._notify()
        return {"ok": removed, "overview": self.list_macros()}

    def list_macros(self) -> Dict[str, Any]:
        items: List[Dict[str, Any]] = []
        if os.path.isdir(self.macros_dir):
            for fname in sorted(os.listdir(self.macros_dir)):
                if not fname.endswith(".json"):
                    continue
                try:
                    with open(os.path.join(self.macros_dir, fname), "r", encoding="utf-8") as f:
                        data = json.load(f)
                    if isinstance(data, dict) and data.get("id"):
                        items.append(data)
                except Exception:
                    continue
        items.sort(key=lambda m: int(m.get("updatedAt") or m.get("createdAt") or 0), reverse=True)
        return {
            "recording": self.is_recording(),
            "activeName": self._active_name if self.is_recording() else "",
            "macrosDir": self.macros_dir,
            "macros": items,
        }

    def replay_macro(
        self,
        macro_id: str,
        stop_event: Optional[threading.Event] = None,
        fast: bool = False,
    ) -> Dict[str, Any]:
        macro = self.get_macro(macro_id)
        if not macro:
            return {"ok": False, "error": f"Unknown macro: {macro_id}"}
        if self.controller is None:
            return {"ok": False, "error": "Controller not attached."}
        steps = macro.get("steps") or []
        executed = 0
        errors: List[str] = []
        for idx, step in enumerate(steps):
            if stop_event is not None and stop_event.is_set():
                return {"ok": False, "cancelled": True, "executed": executed, "error": "Replay cancelled"}
            if not fast:
                delay_s = min(max(float(step.get("delayMs") or 120) / 1000.0, 0.05), 1.8)
                time.sleep(delay_s)
            kind = str(step.get("kind") or "")
            try:
                if kind == "click":
                    res = self.controller.execute(
                        "click_coordinates",
                        {
                            "x": int(step.get("x", 0)),
                            "y": int(step.get("y", 0)),
                            "doubleClick": int(step.get("clicks", 1)) >= 2,
                            "button": str(step.get("button") or "left"),
                        },
                    )
                elif kind == "type_text":
                    res = self.controller.execute(
                        "type_text",
                        {"text": str(step.get("text") or ""), "pressEnter": False},
                    )
                elif kind == "hotkey":
                    res = self.controller.execute(
                        "press_hotkey",
                        {"keys": str(step.get("keys") or "")},
                    )
                elif kind == "open_url":
                    res = self.controller.execute(
                        "open_url",
                        {"url": str(step.get("url") or "")},
                    )
                else:
                    continue
                if isinstance(res, dict) and not res.get("ok"):
                    errors.append(f"Step {idx + 1} ({kind}): {res.get('error') or 'failed'}")
                else:
                    executed += 1
            except Exception as exc:
                errors.append(f"Step {idx + 1} ({kind}): {exc}")

        return {
            "ok": len(errors) == 0,
            "macroId": macro["id"],
            "name": macro["name"],
            "executed": executed,
            "totalSteps": len(steps),
            "errors": errors,
        }

    def promote_to_cron(
        self,
        macro_id: str,
        memory_store: Any,
        schedule_type: str = "daily",
        schedule_value: str = "09:00",
        title: Optional[str] = None,
    ) -> Dict[str, Any]:
        macro = self.get_macro(macro_id)
        if not macro:
            return {"ok": False, "error": f"Unknown macro: {macro_id}"}
        job_title = str(title or f"Macro: {macro['name']}").strip()
        instr = macro.get("description") or f"Replay recorded workflow '{macro['name']}' ({macro.get('stepCount', 0)} steps)"
        res = memory_store.create_cron_job(
            title=job_title,
            instruction=instr,
            schedule_type=schedule_type,
            schedule_value=schedule_value,
            auto_execute=True,
            action_type="macro",
            action_target=macro["id"],
        )
        return {"ok": bool(res.get("ok", True)), "macro": macro, **res}
