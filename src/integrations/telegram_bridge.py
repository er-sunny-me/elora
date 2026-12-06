"""Telegram Remote PC Bridge: control Elora/Rose securely from Telegram with chat_id whitelist."""
import base64
import logging
import re
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Set

import requests

logger = logging.getLogger("rose.telegram")

TELEGRAM_API_BASE = "https://api.telegram.org"


def parse_chat_ids(raw: str) -> Set[str]:
    tokens = re.split(r"[\s,;]+", str(raw or "").strip())
    return {t for t in tokens if t and re.fullmatch(r"-?\d+", t)}


class TelegramRemoteBridge:
    """Long-polling Telegram Bot API bridge with strict chat_id authorization."""

    def __init__(
        self,
        token_getter: Callable[[], str],
        enabled_getter: Callable[[], bool],
        allowed_chat_ids_getter: Callable[[], str],
        on_prompt: Callable[[str], str],
        on_status: Callable[[], str],
        on_screenshot: Callable[[], Optional[bytes]],
        on_battle: Optional[Callable[[str], str]] = None,
        on_session_command: Optional[Callable[[str, Optional[str]], str]] = None,
        on_log: Optional[Callable[[str, str], None]] = None,
        http_session: Any = None,
    ):
        self._token_getter = token_getter
        self._enabled_getter = enabled_getter
        self._allowed_ids_getter = allowed_chat_ids_getter
        self._on_prompt = on_prompt
        self._on_status = on_status
        self._on_screenshot = on_screenshot
        self._on_battle = on_battle
        self._on_session_command = on_session_command
        self._on_log = on_log
        self._http = http_session or requests.Session()

        self._lock = threading.RLock()
        self._running = False
        self._thread: Optional[threading.Thread] = None
        self._offset: int = 0
        self._bot_username: str = ""
        self._last_error: str = ""
        self._last_message_at: Optional[int] = None
        self._messages_handled: int = 0

    def _token(self) -> str:
        try:
            return str(self._token_getter() or "").strip()
        except Exception:
            return ""

    def _allowed_ids(self) -> Set[str]:
        try:
            return parse_chat_ids(self._allowed_ids_getter())
        except Exception:
            return set()

    def _log(self, who: str, text: str) -> None:
        if self._on_log:
            try:
                self._on_log(who, text)
            except Exception:
                pass

    def _api(self, method: str, data: Optional[Dict[str, Any]] = None, files: Any = None, timeout: float = 15.0) -> Dict[str, Any]:
        tok = self._token()
        if not tok:
            raise ValueError("Telegram Bot Token is empty.")
        url = f"{TELEGRAM_API_BASE}/bot{tok}/{method}"
        if files is not None:
            resp = self._http.post(url, data=data or {}, files=files, timeout=timeout)
        else:
            resp = self._http.post(url, json=data or {}, timeout=timeout)
        payload = resp.json()
        if not resp.ok or not payload.get("ok"):
            desc = payload.get("description") if isinstance(payload, dict) else resp.text
            raise RuntimeError(str(desc or f"Telegram HTTP {resp.status_code}"))
        return payload

    def send_text(self, chat_id: str, text: str) -> bool:
        body = str(text or "").strip() or "(Empty response)"
        # Telegram caps single messages at 4096 chars
        for i in range(0, len(body), 3900):
            self._api("sendMessage", {"chat_id": chat_id, "text": body[i : i + 3900]}, timeout=15.0)
        return True

    def send_photo(self, chat_id: str, image_bytes: bytes, caption: str = "") -> bool:
        files = {"photo": ("screen.jpg", image_bytes, "image/jpeg")}
        data: Dict[str, Any] = {"chat_id": chat_id}
        if caption:
            data["caption"] = str(caption)[:950]
        self._api("sendPhoto", data=data, files=files, timeout=25.0)
        return True

    def test_connection(self) -> Dict[str, Any]:
        try:
            res = self._api("getMe", timeout=10.0)
            info = res.get("result") or {}
            uname = str(info.get("username") or "")
            with self._lock:
                self._bot_username = uname
                self._last_error = ""
            return {
                "ok": True,
                "username": uname,
                "firstName": info.get("first_name") or "",
                "allowedChatIds": sorted(self._allowed_ids()),
            }
        except Exception as exc:
            with self._lock:
                self._last_error = str(exc)
            return {"ok": False, "error": str(exc)}

    def detect_recent_chat_id(self) -> Dict[str, Any]:
        """Peek recent updates to help user auto-fill their Telegram chat_id during setup."""
        try:
            res = self._api("getUpdates", {"timeout": 1, "limit": 20}, timeout=10.0)
            updates = res.get("result") or []
            seen: List[Dict[str, str]] = []
            for upd in reversed(updates):
                msg = upd.get("message") or upd.get("edited_message") or {}
                chat = msg.get("chat") or {}
                cid = chat.get("id")
                if cid is None:
                    continue
                scid = str(cid)
                if not any(x["chatId"] == scid for x in seen):
                    seen.append(
                        {
                            "chatId": scid,
                            "username": str(chat.get("username") or ""),
                            "name": str(chat.get("first_name") or chat.get("title") or scid),
                            "sampleText": str(msg.get("text") or "")[:60],
                        }
                    )
            if not seen:
                return {"ok": False, "error": "No recent messages found. Send /start to your bot in Telegram first."}
            return {"ok": True, "chatId": seen[0]["chatId"], "chats": seen}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def handle_update(self, update: Dict[str, Any]) -> Dict[str, Any]:
        """Process one Telegram update dictionary deterministically."""
        upd_id = int(update.get("update_id") or 0)
        if upd_id >= self._offset:
            self._offset = upd_id + 1

        msg = update.get("message") or update.get("edited_message")
        if not isinstance(msg, dict):
            return {"ok": True, "ignored": "non_message"}
        chat = msg.get("chat") or {}
        chat_id = str(chat.get("id") or "").strip()
        text = str(msg.get("text") or msg.get("caption") or "").strip()
        if not chat_id or not text:
            return {"ok": True, "ignored": "empty"}

        allowed = self._allowed_ids()
        if not allowed or chat_id not in allowed:
            logger.warning("Blocked unauthorized Telegram chat_id=%s", chat_id)
            return {"ok": False, "blocked": True, "chatId": chat_id}

        with self._lock:
            self._last_message_at = int(time.time() * 1000)
            self._messages_handled += 1

        sender = str((msg.get("from") or {}).get("username") or chat.get("first_name") or chat_id)
        self._log(f"Telegram ({sender})", text)

        low = text.lower()
        if low.startswith("/start") or low.startswith("/help"):
            reply = (
                "Elora / Rose Remote Bridge Ready.\n"
                "Commands:\n"
                "• /status — PC & agent status\n"
                "• /screen — Live desktop screenshot\n"
                "• /battle <prompt> — Side-by-side Provider Battle\n"
                "• /new [label] — Start a fresh chat session (old one is saved)\n"
                "• /sessions — List saved chat sessions\n"
                "• Or send any instruction directly (e.g. 'repo pull karke test chalao aur screenshot bhejo')."
            )
            self.send_text(chat_id, reply)
            return {"ok": True, "action": "help", "chatId": chat_id}

        if low == "/status" or low.startswith("/status "):
            status_txt = self._on_status()
            self.send_text(chat_id, status_txt)
            return {"ok": True, "action": "status", "chatId": chat_id}

        if low in ("/screen", "/screenshot", "screenshot"):
            img = self._on_screenshot()
            if img:
                self.send_photo(chat_id, img, caption="Live Desktop Screen")
                return {"ok": True, "action": "screen", "chatId": chat_id}
            self.send_text(chat_id, "Screenshot capture unavailable right now.")
            return {"ok": False, "action": "screen", "chatId": chat_id}

        if low == "/sessions" or low.startswith("/sessions "):
            if self._on_session_command:
                self.send_text(chat_id, self._on_session_command("list", None))
                return {"ok": True, "action": "sessions", "chatId": chat_id}
            self.send_text(chat_id, "Session listing is unavailable right now.")
            return {"ok": False, "action": "sessions", "chatId": chat_id}

        if low == "/new" or low.startswith("/new "):
            if self._on_session_command:
                label = text[4:].strip() or None
                self.send_text(chat_id, self._on_session_command("new", label))
                return {"ok": True, "action": "new_session", "chatId": chat_id}
            self.send_text(chat_id, "Starting a new session is unavailable right now.")
            return {"ok": False, "action": "new_session", "chatId": chat_id}

        if low.startswith("/battle "):
            goal = text[8:].strip()
            if not goal:
                self.send_text(chat_id, "Usage: /battle <prompt>")
                return {"ok": False, "action": "battle", "chatId": chat_id}
            if self._on_battle:
                self.send_text(chat_id, f"Launching Provider Battle: {goal[:120]}...")
                res_txt = self._on_battle(goal)
                self.send_text(chat_id, res_txt)
                return {"ok": True, "action": "battle", "chatId": chat_id}

        prompt = text[5:].strip() if low.startswith("/ask ") else text
        reply_txt = self._on_prompt(prompt)
        self.send_text(chat_id, reply_txt)

        if any(k in low for k in ("screenshot", "screen bhej", "screen dikh", "photo bhej")):
            img = self._on_screenshot()
            if img:
                self.send_photo(chat_id, img, caption="Result Screenshot")
        return {"ok": True, "action": "prompt", "chatId": chat_id}

    def start(self) -> None:
        with self._lock:
            if not self._enabled_getter() or not self._token():
                return
            if self._running and self._thread and self._thread.is_alive():
                return
            self._running = True
            self._thread = threading.Thread(target=self._poll_loop, daemon=True, name="RoseTelegramBridge")
            self._thread.start()

    def stop(self, timeout: float = 3.0) -> None:
        with self._lock:
            self._running = False
            t = self._thread
        if t is not None and t.is_alive() and t is not threading.current_thread():
            t.join(timeout=timeout)
        with self._lock:
            if self._thread is not None and not self._thread.is_alive():
                self._thread = None

    def sync_with_settings(self) -> None:
        should_run = False
        try:
            should_run = bool(self._enabled_getter() and self._token())
        except Exception:
            should_run = False
        if should_run:
            if not self._running:
                self.start()
        else:
            if self._running:
                self.stop()

    def _poll_loop(self) -> None:
        me = self.test_connection()
        if not me.get("ok"):
            logger.warning("Telegram getMe check failed: %s", me.get("error"))
        while self._running:
            try:
                if not self._enabled_getter() or not self._token():
                    time.sleep(1.0)
                    continue
                res = self._api(
                    "getUpdates",
                    {"offset": self._offset, "timeout": 20, "allowed_updates": ["message", "edited_message"]},
                    timeout=30.0,
                )
                with self._lock:
                    self._last_error = ""
                for upd in res.get("result") or []:
                    if not self._running:
                        break
                    try:
                        self.handle_update(upd)
                    except Exception as exc:
                        logger.exception("Telegram update handling failed: %s", exc)
            except Exception as exc:
                with self._lock:
                    self._last_error = str(exc)[:240]
                if self._running:
                    time.sleep(3.0)

    def status(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "enabled": bool(self._enabled_getter()) if callable(self._enabled_getter) else False,
                "running": bool(self._running and self._thread and self._thread.is_alive()),
                "hasToken": bool(self._token()),
                "botUsername": self._bot_username,
                "allowedChatIds": sorted(self._allowed_ids()),
                "lastError": self._last_error,
                "lastMessageAt": self._last_message_at,
                "messagesHandled": self._messages_handled,
            }
