"""WebSocket RPC bridge connecting Rose to the Chrome Extension (Rose AI Browser Bridge)."""
import asyncio
import json
import threading
import time
import uuid
from typing import Any, Callable, Dict, Optional

from src.core.paths import CHROME_EXTENSION_DIR


class ChromeExtensionBridge:
    """Thread-safe RPC bridge to the connected MV3 Chrome Extension."""

    def __init__(self, on_status_change: Optional[Callable[[Dict[str, Any]], None]] = None):
        self._lock = threading.Lock()
        self._ws: Any = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._meta: Dict[str, Any] = {}
        self._connected_at: Optional[float] = None
        self._last_seen_at: Optional[float] = None
        self._pending: Dict[str, Dict[str, Any]] = {}
        self._active_tab_id: Optional[int] = None
        self.on_status_change = on_status_change

    def is_connected(self) -> bool:
        with self._lock:
            return self._ws is not None and self._loop is not None and not self._loop.is_closed()

    def attach(self, ws: Any, loop: asyncio.AbstractEventLoop, meta: Optional[Dict[str, Any]] = None) -> None:
        with self._lock:
            self._ws = ws
            self._loop = loop
            self._meta = dict(meta or {})
            now = time.time()
            self._connected_at = now
            self._last_seen_at = now
        self._emit_status()

    def detach(self, ws: Any = None) -> None:
        changed = False
        pending_events = []
        with self._lock:
            if ws is None or self._ws is ws:
                if self._ws is not None:
                    changed = True
                self._ws = None
                self._loop = None
                for entry in self._pending.values():
                    entry["result"] = {"ok": False, "error": "Chrome extension disconnected."}
                    pending_events.append(entry["event"])
                self._pending.clear()
        for ev in pending_events:
            ev.set()
        if changed:
            self._emit_status()

    def handle_message(self, msg: Dict[str, Any]) -> bool:
        if not isinstance(msg, dict):
            return False
        mtype = msg.get("type")
        if mtype == "extension_ping":
            with self._lock:
                self._last_seen_at = time.time()
            return True
        if mtype == "extension_hello":
            with self._lock:
                self._meta.update({k: v for k, v in msg.items() if k != "type"})
                self._last_seen_at = time.time()
            self._emit_status()
            return True
        if mtype == "extension_result":
            req_id = str(msg.get("requestId") or "")
            res = msg.get("result")
            ev = None
            with self._lock:
                self._last_seen_at = time.time()
                entry = self._pending.get(req_id)
                if entry is not None:
                    entry["result"] = res if isinstance(res, dict) else {"ok": True, "result": res}
                    ev = entry["event"]
                    tab_id = entry["result"].get("tabId")
                    if isinstance(tab_id, int):
                        self._active_tab_id = tab_id
            if ev is not None:
                ev.set()
            return True
        return False

    def _emit_status(self) -> None:
        if callable(self.on_status_change):
            try:
                self.on_status_change(self.status())
            except Exception:
                pass

    def status(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "connected": self._ws is not None and self._loop is not None and not self._loop.is_closed(),
                "version": str(self._meta.get("version") or ""),
                "controlledCount": int(self._meta.get("controlledCount") or 0),
                "activeTabId": self._active_tab_id,
                "extensionPath": str(CHROME_EXTENSION_DIR),
                "lastSeenAt": self._last_seen_at,
            }

    def call(self, command: str, args: Optional[Dict[str, Any]] = None, timeout: float = 16.0) -> Dict[str, Any]:
        with self._lock:
            ws = self._ws
            loop = self._loop
            if ws is None or loop is None or loop.is_closed():
                return {"ok": False, "error": "Chrome extension bridge is not connected."}
            req_id = uuid.uuid4().hex
            ev = threading.Event()
            entry: Dict[str, Any] = {"event": ev, "result": None}
            self._pending[req_id] = entry

        payload = json.dumps(
            {
                "type": "extension_command",
                "requestId": req_id,
                "command": command,
                "args": args or {},
            }
        )

        async def _send() -> None:
            await ws.send(payload)

        try:
            fut = asyncio.run_coroutine_threadsafe(_send(), loop)
            fut.result(timeout=3.0)
        except Exception as exc:
            with self._lock:
                self._pending.pop(req_id, None)
            self.detach(ws)
            return {"ok": False, "error": f"Extension send failed: {exc}"}

        if not ev.wait(timeout=max(1.0, float(timeout))):
            with self._lock:
                self._pending.pop(req_id, None)
            return {"ok": False, "timedOut": True, "error": f"Chrome extension '{command}' timed out after {timeout}s."}

        with self._lock:
            self._pending.pop(req_id, None)
        res = entry.get("result")
        return res if isinstance(res, dict) else {"ok": False, "error": "Empty extension response."}

    def open_url(self, url: str, new_tab: bool = False, background: bool = False) -> Dict[str, Any]:
        return self.call("open_url", {"url": url, "newTab": bool(new_tab), "background": bool(background)}, timeout=20.0)

    def snapshot(self, interactive: bool = True, tab_id: Optional[int] = None) -> Dict[str, Any]:
        payload: Dict[str, Any] = {"interactive": bool(interactive)}
        if tab_id is not None:
            payload["tabId"] = int(tab_id)
        return self.call("snapshot", payload, timeout=12.0)

    def click(self, target: str, tab_id: Optional[int] = None) -> Dict[str, Any]:
        payload: Dict[str, Any] = {"target": target}
        if tab_id is not None:
            payload["tabId"] = int(tab_id)
        return self.call("click", payload, timeout=14.0)

    def drag(
        self,
        target: str,
        to_target: str = "",
        dx: int = 0,
        dy: int = 0,
        tab_id: Optional[int] = None,
        value: Optional[float] = None,
    ) -> Dict[str, Any]:
        return self._command(
            "drag",
            {"target": target, "toTarget": to_target, "dx": int(dx), "dy": int(dy),
             "tabId": tab_id, "value": value},
            timeout=20,
        )

    def fill(self, target: str, text: str, submit: bool = False, tab_id: Optional[int] = None) -> Dict[str, Any]:
        payload: Dict[str, Any] = {"target": target, "text": text, "submit": bool(submit)}
        if tab_id is not None:
            payload["tabId"] = int(tab_id)
        return self.call("fill", payload, timeout=14.0)

    def get_text(self, target: str = "body", tab_id: Optional[int] = None) -> Dict[str, Any]:
        payload: Dict[str, Any] = {"target": target or "body"}
        if tab_id is not None:
            payload["tabId"] = int(tab_id)
        return self.call("get_text", payload, timeout=12.0)

    def wait(self, target_or_ms: str = "2000", tab_id: Optional[int] = None) -> Dict[str, Any]:
        payload: Dict[str, Any] = {"targetOrMs": str(target_or_ms or "2000")}
        if tab_id is not None:
            payload["tabId"] = int(tab_id)
        return self.call("wait", payload, timeout=18.0)

    def press(self, key: str, tab_id: Optional[int] = None) -> Dict[str, Any]:
        payload: Dict[str, Any] = {"key": key}
        if tab_id is not None:
            payload["tabId"] = int(tab_id)
        return self.call("press", payload, timeout=10.0)

    def scroll(self, direction: str = "down", pixels: int = 700, tab_id: Optional[int] = None) -> Dict[str, Any]:
        payload: Dict[str, Any] = {"direction": direction, "pixels": int(pixels or 700)}
        if tab_id is not None:
            payload["tabId"] = int(tab_id)
        return self.call("scroll", payload, timeout=10.0)

    def tabs(
        self,
        action: str = "list",
        value: str = "",
        tab_id: Optional[int] = None,
        background: bool = False,
    ) -> Dict[str, Any]:
        payload: Dict[str, Any] = {"action": action, "value": value, "background": bool(background)}
        if tab_id is not None:
            payload["tabId"] = int(tab_id)
        return self.call("tabs", payload, timeout=12.0)

    def release_tabs(self) -> Dict[str, Any]:
        return self.call("tabs", {"action": "release"}, timeout=8.0)
