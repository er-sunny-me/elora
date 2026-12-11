"""Save-password prompts for browser sign-ins (like Chrome's popup).

Flow: the Chrome extension detects a login submission and POSTs the
credentials to the local backend only. They are held HERE, in memory
only — never on disk, never in logs, never in a broadcast, never in
LLM/agent context. The dashboard gets a blind prompt (domain + masked
login id); only if the human clicks Save does the password move into
the DPAPI vault. Unanswered prompts expire after ``ttl_seconds`` and
the password is dropped with them.

Blind-vault invariant: the only payloads leaving this module are
``vault_save_prompt`` / ``vault_save_prompt_closed`` / ``vault_changed``
broadcasts and small ok/error dicts — none contain the password or the
full username.
"""
import secrets
import threading
import time
from typing import Any, Callable, Dict, Optional

from src.core.vault_manager import mask_username, normalize_domain

PROMPT_TTL_SECONDS = 120.0
MAX_PENDING_PROMPTS = 3


class VaultSavePromptManager:
    def __init__(
        self,
        vault,
        broadcast: Callable[[Dict[str, Any]], None],
        ttl_seconds: float = PROMPT_TTL_SECONDS,
        max_pending: int = MAX_PENDING_PROMPTS,
        clock: Callable[[], float] = time.time,
    ):
        self.vault = vault
        self._broadcast = broadcast
        self._ttl = float(ttl_seconds)
        self._max_pending = int(max_pending)
        self._clock = clock
        self._lock = threading.Lock()
        # prompt_id -> {domain, siteUrl, username, password, isUpdate,
        #               entryId, expiresAt}  (memory only, by design)
        self._pending: Dict[str, Dict[str, Any]] = {}

    # ------------------------------------------------------------------
    def _purge_expired_locked(self) -> None:
        now = self._clock()
        expired = [pid for pid, p in self._pending.items() if p["expiresAt"] <= now]
        for pid in expired:
            del self._pending[pid]
            self._broadcast({"type": "vault_save_prompt_closed", "promptId": pid})

    def submit(self, site_url: str, username: str, password: str) -> Dict[str, Any]:
        """Register a detected sign-in. Returns whether a popup was
        raised; the return value never contains secret material."""
        domain = normalize_domain(site_url)
        user = str(username or "").strip()[:200]
        if not domain or not password:
            return {"ok": True, "prompted": False, "reason": "empty"}
        if self.vault.is_never_site(domain):
            return {"ok": True, "prompted": False, "reason": "never"}
        match = self.vault.find_login_match(domain, user, password)
        if match["status"] == "identical":
            return {"ok": True, "prompted": False, "reason": "already-saved"}

        with self._lock:
            self._purge_expired_locked()
            for pending in self._pending.values():
                if pending["domain"] == domain and pending["username"].lower() == user.lower():
                    return {"ok": True, "prompted": False, "reason": "duplicate"}
            if len(self._pending) >= self._max_pending:
                return {"ok": True, "prompted": False, "reason": "busy"}
            prompt_id = secrets.token_urlsafe(16)
            self._pending[prompt_id] = {
                "domain": domain,
                "siteUrl": str(site_url or "").strip()[:300],
                "username": user,
                "password": password,
                "isUpdate": match["status"] == "update",
                "entryId": match["entryId"],
                "expiresAt": self._clock() + self._ttl,
            }
        self._broadcast(
            {
                "type": "vault_save_prompt",
                "promptId": prompt_id,
                "domain": domain,
                "siteUrl": str(site_url or "").strip()[:300],
                "usernameMasked": mask_username(user),
                "isUpdate": match["status"] == "update",
                "expiresInSec": int(self._ttl),
            }
        )
        return {"ok": True, "prompted": True, "promptId": prompt_id}

    def _take(self, prompt_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            self._purge_expired_locked()
            return self._pending.pop(str(prompt_id or ""), None)

    def accept(self, prompt_id: str) -> Dict[str, Any]:
        """Human clicked Save: move the password into the vault."""
        pending = self._take(prompt_id)
        if pending is None:
            return {"ok": False, "error": "This save prompt has expired."}
        self._broadcast({"type": "vault_save_prompt_closed", "promptId": str(prompt_id)})
        if pending["isUpdate"] and pending["entryId"]:
            res = self.vault.update_password(int(pending["entryId"]), pending["password"])
        else:
            user = pending["username"]
            res = self.vault.save_entry(
                label=pending["domain"],
                site_url=pending["siteUrl"] or f"https://{pending['domain']}",
                username="" if "@" in user else user,
                email=user if "@" in user else "",
                password=pending["password"],
            )
        if res.get("ok"):
            self._broadcast({"type": "vault_changed"})
        return res

    def dismiss(self, prompt_id: str, never: bool = False) -> Dict[str, Any]:
        """Human clicked Not now / Never for this site."""
        pending = self._take(prompt_id)
        if pending is None:
            return {"ok": False, "error": "This save prompt has expired."}
        self._broadcast({"type": "vault_save_prompt_closed", "promptId": str(prompt_id)})
        if never:
            self.vault.add_never_site(pending["domain"])
            self._broadcast({"type": "vault_changed"})
        return {"ok": True, "never": bool(never)}

    def pending_count(self) -> int:
        with self._lock:
            self._purge_expired_locked()
            return len(self._pending)
