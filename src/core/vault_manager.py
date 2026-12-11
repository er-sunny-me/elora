"""Zero-Eyes DPAPI Password Manager & Blind Autofill Vault.

STRICT SECURITY INVARIANT:
- Raw usernames, Gmails/emails, IDs, and passwords are encrypted at rest with Windows DPAPI.
- AI/LLM tools ONLY ever see blind metadata (`id`, `label`, `siteUrl`, `domain`, `hasUsername`, `hasEmail`, `hasPassword`).
- Autofill and copy-paste execute purely inside local Python without returning secrets or form values to the agent.
"""
import base64
import ctypes
import ctypes.wintypes as wt
import os
import re
import time
import urllib.parse
from typing import Any, Dict, List, Optional

import pyautogui
import pyperclip

from src.intelligence.schema import now_utc_ms


class _DATA_BLOB(ctypes.Structure):
    _fields_ = [("cbData", wt.DWORD), ("pbData", ctypes.POINTER(ctypes.c_byte))]


def _protect_secret(plaintext: str) -> str:
    clean = str(plaintext or "")
    if not clean:
        return ""
    if os.name == "nt":
        crypt32 = ctypes.windll.crypt32
        kernel32 = ctypes.windll.kernel32
        raw = clean.encode("utf-8")
        buf = ctypes.create_string_buffer(raw, len(raw))
        in_blob = _DATA_BLOB(len(raw), ctypes.cast(buf, ctypes.POINTER(ctypes.c_byte)))
        out_blob = _DATA_BLOB()
        if not crypt32.CryptProtectData(ctypes.byref(in_blob), "RoseVault", None, None, None, 0, ctypes.byref(out_blob)):
            raise ctypes.WinError()
        try:
            enc = ctypes.string_at(out_blob.pbData, out_blob.cbData)
            return "dpapi:" + base64.b64encode(enc).decode("ascii")
        finally:
            kernel32.LocalFree(out_blob.pbData)
    # Non-Windows fallback obfuscation (never reached on Windows desktop)
    return "b64:" + base64.b64encode(clean.encode("utf-8")).decode("ascii")


def _unprotect_secret(token: str) -> str:
    tok = str(token or "")
    if not tok:
        return ""
    if tok.startswith("dpapi:") and os.name == "nt":
        crypt32 = ctypes.windll.crypt32
        kernel32 = ctypes.windll.kernel32
        enc = base64.b64decode(tok[6:])
        buf = ctypes.create_string_buffer(enc, len(enc))
        in_blob = _DATA_BLOB(len(enc), ctypes.cast(buf, ctypes.POINTER(ctypes.c_byte)))
        out_blob = _DATA_BLOB()
        if not crypt32.CryptUnprotectData(ctypes.byref(in_blob), None, None, None, None, 0, ctypes.byref(out_blob)):
            raise ctypes.WinError()
        try:
            dec = ctypes.string_at(out_blob.pbData, out_blob.cbData)
            return dec.decode("utf-8")
        finally:
            kernel32.LocalFree(out_blob.pbData)
    if tok.startswith("b64:"):
        return base64.b64decode(tok[4:]).decode("utf-8")
    return ""


def encrypt_secret_at_rest(plaintext: str) -> str:
    """Encrypt a secret for storage using the same DPAPI path as the vault.

    Public wrapper so other local stores (app settings) don't reach into
    the vault's private helpers. Empty input stays empty.
    """
    return _protect_secret(str(plaintext or ""))


def decrypt_secret_at_rest(token: str) -> str:
    """Inverse of encrypt_secret_at_rest, with legacy-plaintext fallback.

    Values written before encryption-at-rest existed are stored bare;
    those pass through unchanged so existing rows/files keep working and
    get upgraded on their next write.
    """
    tok = str(token or "")
    if tok.startswith(("dpapi:", "b64:")):
        return _unprotect_secret(tok)
    return tok


def normalize_domain(site_url: str) -> str:
    raw = (site_url or "").strip().lower()
    if not raw:
        return ""
    if "://" not in raw and "." in raw:
        raw = "https://" + raw
    try:
        parsed = urllib.parse.urlparse(raw)
        host = (parsed.hostname or raw).lower()
        if host.startswith("www."):
            host = host[4:]
        return host[:120]
    except Exception:
        return raw[:120]


def mask_username(username: str) -> str:
    """Mask a login id for display in the save-password popup.

    Keeps just enough for the human to recognise the account
    (``a•••@gmail.com`` / ``h•••9``); the full value never reaches the
    dashboard, broadcasts, or logs.
    """
    clean = str(username or "").strip()
    if not clean:
        return ""
    if "@" in clean:
        local, _, domain = clean.partition("@")
        head = local[:1]
        return f"{head}•••@{domain}" if domain else f"{head}•••"
    if len(clean) <= 2:
        return clean[:1] + "•••"
    return f"{clean[:1]}•••{clean[-1:]}"


def _paste_secret_blind(secret: str) -> None:
    """Copy a secret to clipboard temporarily, paste via Ctrl+V, and wipe clipboard immediately."""
    if not secret:
        return
    try:
        pyperclip.copy(secret)
        time.sleep(0.06)
        pyautogui.hotkey("ctrl", "v")
        time.sleep(0.08)
    finally:
        try:
            pyperclip.copy("")
        except Exception:
            pass


def _find_browser_refs_from_snapshot(snapshot_text: str) -> Dict[str, Optional[str]]:
    """Parse accessibility snapshot lines inside local Python to locate login/email and password refs."""
    user_ref: Optional[str] = None
    pass_ref: Optional[str] = None
    submit_ref: Optional[str] = None

    for line in (snapshot_text or "").splitlines():
        m_ref = re.search(r"\[ref=([^\]]+)\]|@(e\d+)", line)
        if not m_ref:
            continue
        ref = m_ref.group(1) or ("@" + m_ref.group(2))
        if not ref.startswith("@") and ref.startswith("e"):
            ref = "@" + ref
        low = line.lower()

        is_input = any(t in low for t in ("textbox", "input", "combobox", "searchbox"))
        if is_input:
            if any(k in low for k in ("password", "passcode", "pin", "pwd")):
                if pass_ref is None:
                    pass_ref = ref
                continue
            if any(k in low for k in ("email", "e-mail", "gmail", "username", "user name", "user id", "userid", "login", "account", "phone")):
                if user_ref is None:
                    user_ref = ref
                continue
            if user_ref is None and pass_ref is None:
                user_ref = ref

        if "button" in low and any(k in low for k in ("sign in", "log in", "login", "continue", "next", "submit")):
            if submit_ref is None:
                submit_ref = ref

    return {"userRef": user_ref, "passRef": pass_ref, "submitRef": submit_ref}


class BlindPasswordVault:
    def __init__(self, store, user_id: str = "local_user"):
        self.store = store
        self.user_id = user_id

    @staticmethod
    def _to_blind_meta(row: Any) -> Dict[str, Any]:
        return {
            "id": int(row["id"]),
            "label": row["label"],
            "siteUrl": row["site_url"],
            "domain": row["domain"],
            "hasUsername": bool(row["username_enc"]),
            "hasEmail": bool(row["email_enc"]),
            "hasPassword": bool(row["password_enc"]),
            "lastUsedAt": row["last_used_at"],
            "updatedAt": row["updated_at"],
        }

    def list_entries_blind(self, query: str = "") -> List[Dict[str, Any]]:
        """Return ONLY metadata — NEVER returns usernames, emails/Gmails, passwords, or notes."""
        q = (query or "").strip().lower()
        q_dom = normalize_domain(q) if "." in q else q
        with self.store._lock, self.store._connect() as conn:
            rows = conn.execute(
                "SELECT id, label, site_url, domain, username_enc, email_enc, password_enc, last_used_at, updated_at "
                "FROM vault_credentials WHERE user_id=? ORDER BY COALESCE(last_used_at, updated_at) DESC",
                (self.user_id,),
            ).fetchall()
        out = []
        for r in rows:
            hay = f"{r['label']} {r['site_url']} {r['domain']}".lower()
            if q and (q not in hay and (not q_dom or q_dom not in hay)):
                continue
            out.append(self._to_blind_meta(r))
        return out

    def save_entry(
        self,
        label: str,
        site_url: str,
        username: str = "",
        email: str = "",
        password: str = "",
        notes: str = "",
        entry_id: Optional[int] = None,
    ) -> Dict[str, Any]:
        clean_label = (label or "").strip()[:120]
        clean_url = (site_url or "").strip()[:300]
        domain = normalize_domain(clean_url or clean_label)
        if not clean_label:
            clean_label = domain or "Saved Account"

        u_enc = _protect_secret(username) if username else ""
        e_enc = _protect_secret(email) if email else ""
        p_enc = _protect_secret(password) if password else ""
        # Notes are encrypted too: users routinely park recovery codes /
        # 2FA hints there, and they previously sat in the DB as plaintext
        # while every other credential field was DPAPI-protected.
        notes_enc = _protect_secret((notes or "").strip()[:300])
        now = now_utc_ms()

        with self.store._lock, self.store._connect() as conn:
            if entry_id:
                existing = conn.execute(
                    "SELECT * FROM vault_credentials WHERE user_id=? AND id=?",
                    (self.user_id, int(entry_id)),
                ).fetchone()
                if not existing:
                    return {"ok": False, "error": f"Vault entry #{entry_id} not found."}
                conn.execute(
                    """
                    UPDATE vault_credentials
                    SET label=?, site_url=?, domain=?,
                        username_enc=CASE WHEN ? != '' THEN ? ELSE username_enc END,
                        email_enc=CASE WHEN ? != '' THEN ? ELSE email_enc END,
                        password_enc=CASE WHEN ? != '' THEN ? ELSE password_enc END,
                        notes=?, updated_at=?
                    WHERE id=?
                    """,
                    (
                        clean_label,
                        clean_url,
                        domain,
                        u_enc,
                        u_enc,
                        e_enc,
                        e_enc,
                        p_enc,
                        p_enc,
                        notes_enc,
                        now,
                        int(entry_id),
                    ),
                )
                row = conn.execute("SELECT * FROM vault_credentials WHERE id=?", (int(entry_id),)).fetchone()
                return {"ok": True, "entry": self._to_blind_meta(row)}

            cur = conn.execute(
                """
                INSERT INTO vault_credentials(
                    user_id, label, site_url, domain, username_enc, email_enc, password_enc, notes, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    self.user_id,
                    clean_label,
                    clean_url,
                    domain,
                    u_enc,
                    e_enc,
                    p_enc,
                    notes_enc,
                    now,
                    now,
                ),
            )
            row = conn.execute("SELECT * FROM vault_credentials WHERE id=?", (cur.lastrowid,)).fetchone()
            return {"ok": True, "entry": self._to_blind_meta(row)}

    # ---- Save-password prompt support (browser sign-in detection) ----

    def find_login_match(self, domain: str, username: str, password: str) -> Dict[str, Any]:
        """Classify a just-submitted login against saved entries.

        Decryption happens only inside this process; the result carries
        no secret material — just ``identical`` (same domain + login id
        + password already saved), ``update`` (same domain + login id,
        different password), or ``new``.
        """
        dom = normalize_domain(domain)
        user = str(username or "").strip().lower()
        if not dom or not password:
            return {"status": "new", "entryId": None}
        with self.store._lock, self.store._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM vault_credentials WHERE user_id=? AND domain=? "
                "ORDER BY COALESCE(last_used_at, updated_at) DESC",
                (self.user_id, dom),
            ).fetchall()
        for row in rows:
            saved_ids = {
                _unprotect_secret(row["username_enc"]).strip().lower(),
                _unprotect_secret(row["email_enc"]).strip().lower(),
            }
            saved_ids.discard("")
            # A saved entry with no login id, or a submission with no
            # login id, can only be matched on the password itself.
            id_matches = (not user) or (not saved_ids) or (user in saved_ids)
            if not id_matches:
                continue
            if _unprotect_secret(row["password_enc"]) == password:
                return {"status": "identical", "entryId": int(row["id"])}
            if user and user in saved_ids:
                return {"status": "update", "entryId": int(row["id"])}
        return {"status": "new", "entryId": None}

    def update_password(self, entry_id: int, password: str) -> Dict[str, Any]:
        """Replace only the password of an existing entry (label, URL,
        login id and notes are preserved)."""
        if not password:
            return {"ok": False, "error": "Password is empty."}
        p_enc = _protect_secret(password)
        now = now_utc_ms()
        with self.store._lock, self.store._connect() as conn:
            cur = conn.execute(
                "UPDATE vault_credentials SET password_enc=?, updated_at=? "
                "WHERE user_id=? AND id=?",
                (p_enc, now, self.user_id, int(entry_id)),
            )
            if cur.rowcount == 0:
                return {"ok": False, "error": f"Vault entry #{entry_id} not found."}
            row = conn.execute(
                "SELECT * FROM vault_credentials WHERE id=?", (int(entry_id),)
            ).fetchone()
        return {"ok": True, "entry": self._to_blind_meta(row)}

    def _ensure_never_table(self, conn) -> None:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS vault_never_sites (
                user_id TEXT NOT NULL DEFAULT 'local_user',
                domain TEXT NOT NULL,
                created_at INTEGER NOT NULL,
                PRIMARY KEY (user_id, domain)
            )
            """
        )

    def list_never_sites(self) -> List[str]:
        """Domains where the user chose "Never for this site"."""
        with self.store._lock, self.store._connect() as conn:
            self._ensure_never_table(conn)
            rows = conn.execute(
                "SELECT domain FROM vault_never_sites WHERE user_id=? ORDER BY domain",
                (self.user_id,),
            ).fetchall()
        return [str(r["domain"]) for r in rows]

    def is_never_site(self, domain: str) -> bool:
        dom = normalize_domain(domain)
        if not dom:
            return False
        return dom in self.list_never_sites()

    def add_never_site(self, domain: str) -> List[str]:
        dom = normalize_domain(domain)
        if dom:
            with self.store._lock, self.store._connect() as conn:
                self._ensure_never_table(conn)
                conn.execute(
                    "INSERT OR IGNORE INTO vault_never_sites(user_id, domain, created_at) "
                    "VALUES (?, ?, ?)",
                    (self.user_id, dom, now_utc_ms()),
                )
        return self.list_never_sites()

    def remove_never_site(self, domain: str) -> List[str]:
        dom = normalize_domain(domain)
        if dom:
            with self.store._lock, self.store._connect() as conn:
                self._ensure_never_table(conn)
                conn.execute(
                    "DELETE FROM vault_never_sites WHERE user_id=? AND domain=?",
                    (self.user_id, dom),
                )
        return self.list_never_sites()

    def delete_entry(self, entry_id: int) -> bool:
        with self.store._lock, self.store._connect() as conn:
            cur = conn.execute(
                "DELETE FROM vault_credentials WHERE user_id=? AND id=?",
                (self.user_id, int(entry_id)),
            )
            return cur.rowcount > 0

    def reveal_for_local_ui(self, entry_id: int) -> Dict[str, Any]:
        """ONLY for local human UI clicks — never exposed to LLM tools, logs, WS state, or memory exports."""
        with self.store._lock, self.store._connect() as conn:
            row = conn.execute(
                "SELECT * FROM vault_credentials WHERE user_id=? AND id=?",
                (self.user_id, int(entry_id)),
            ).fetchone()
        if not row:
            return {"ok": False, "error": f"Vault entry #{entry_id} not found."}
        return {
            "ok": True,
            "id": int(row["id"]),
            "label": row["label"],
            "siteUrl": row["site_url"],
            "domain": row["domain"],
            "username": _unprotect_secret(row["username_enc"]),
            "email": _unprotect_secret(row["email_enc"]),
            "password": _unprotect_secret(row["password_enc"]),
            "notes": decrypt_secret_at_rest(row["notes"]),
        }

    def _find_best_match(self, query_or_url: str = "", entry_id: Optional[int] = None) -> Optional[Any]:
        with self.store._lock, self.store._connect() as conn:
            if entry_id:
                return conn.execute(
                    "SELECT * FROM vault_credentials WHERE user_id=? AND id=?",
                    (self.user_id, int(entry_id)),
                ).fetchone()
            rows = conn.execute(
                "SELECT * FROM vault_credentials WHERE user_id=? ORDER BY COALESCE(last_used_at, updated_at) DESC",
                (self.user_id,),
            ).fetchall()

        raw = (query_or_url or "").strip().lower()
        if not raw:
            return rows[0] if len(rows) == 1 else None
        if raw.isdigit():
            for r in rows:
                if int(r["id"]) == int(raw):
                    return r

        dom = normalize_domain(raw)
        # Exact domain or label match first
        for r in rows:
            rdom = (r["domain"] or "").lower()
            rlab = (r["label"] or "").lower()
            if (dom and rdom and (dom == rdom or dom.endswith("." + rdom) or rdom.endswith("." + dom))) or rlab == raw:
                return r
        # Substring fallback
        for r in rows:
            hay = f"{r['label']} {r['site_url']} {r['domain']}".lower()
            if raw in hay or (dom and dom in hay):
                return r
        return None

    def blind_autofill(
        self,
        site_or_url: str = "",
        entry_id: Optional[int] = None,
        field: str = "both",
        method: str = "auto",
        browser_provider: Any = None,
        auto_submit: bool = False,
        tab_between: bool = True,
    ) -> Dict[str, Any]:
        """Decrypt and fill/copy-paste credentials locally inside Python without returning secrets to the LLM."""
        row = self._find_best_match(site_or_url, entry_id=entry_id)
        if not row:
            return {
                "ok": False,
                "agentBlind": True,
                "error": f"No saved Vault credential matched '{site_or_url or entry_id}'. Ask user to save it in Pass Vault first.",
            }

        want_field = (field or "both").strip().lower()
        want_user = want_field in ("both", "auto", "username", "email", "gmail", "id")
        want_pass = want_field in ("both", "auto", "password", "pass")

        user_secret = ""
        pass_secret = ""
        username_filled = False
        password_filled = False
        used_method = "copy_paste"

        try:
            raw_email = _unprotect_secret(row["email_enc"])
            raw_user = _unprotect_secret(row["username_enc"])
            if want_field in ("email", "gmail"):
                user_secret = raw_email or raw_user
            elif want_field in ("username", "id"):
                user_secret = raw_user or raw_email
            else:
                user_secret = raw_email or raw_user
            pass_secret = _unprotect_secret(row["password_enc"]) if want_pass else ""

            req_method = (method or "auto").strip().lower()
            browser_worked = False

            # 1. Try agent-browser DOM fill ONLY if attached to the live/CDP browser (avoid launching an extra window)
            if (
                req_method in ("auto", "browser")
                and browser_provider is not None
                and browser_provider.is_available()
                and getattr(browser_provider, "is_cdp_attached", lambda: True)()
            ):
                try:
                    snap = browser_provider.snapshot(interactive=True, compact=True)
                    if snap.get("ok"):
                        refs = _find_browser_refs_from_snapshot(str(snap.get("snapshot") or ""))
                        if want_user and user_secret:
                            u_target = refs.get("userRef") or 'input[type="email"], input[name*="email"], input[name*="user"], input[name*="login"], input[type="text"]'
                            r_u = browser_provider._run(["fill", u_target, user_secret], timeout=15)
                            if r_u.get("ok"):
                                username_filled = True
                                browser_worked = True
                        if want_pass and pass_secret:
                            p_target = refs.get("passRef") or 'input[type="password"]'
                            r_p = browser_provider._run(["fill", p_target, pass_secret], timeout=15)
                            if r_p.get("ok"):
                                password_filled = True
                                browser_worked = True
                        if browser_worked and auto_submit:
                            if refs.get("submitRef"):
                                browser_provider._run(["click", refs["submitRef"]], timeout=15)
                            else:
                                browser_provider._run(["press", "Enter"], timeout=15)
                        if browser_worked:
                            used_method = "browser_direct"
                except Exception:
                    browser_worked = False

            # 2. Blind Clipboard Copy-Paste into focused browser/app window (wipes clipboard right after!)
            if not browser_worked or req_method == "copy_paste":
                used_method = "copy_paste"
                if want_user and user_secret and not username_filled:
                    _paste_secret_blind(user_secret)
                    username_filled = True
                    if want_pass and pass_secret and tab_between:
                        pyautogui.press("tab")
                        time.sleep(0.08)
                if want_pass and pass_secret and not password_filled:
                    _paste_secret_blind(pass_secret)
                    password_filled = True
                if (username_filled or password_filled) and auto_submit:
                    time.sleep(0.08)
                    pyautogui.press("enter")

            with self.store._lock, self.store._connect() as conn:
                conn.execute(
                    "UPDATE vault_credentials SET last_used_at=? WHERE id=?",
                    (now_utc_ms(), int(row["id"])),
                )

            return {
                "ok": bool(username_filled or password_filled),
                "agentBlind": True,
                "method": used_method,
                "vaultId": int(row["id"]),
                "label": row["label"],
                "domain": row["domain"],
                "usernameFilled": username_filled,
                "passwordFilled": password_filled,
                "submitted": bool(auto_submit and (username_filled or password_filled)),
                "clipboardWiped": True,
            }
        finally:
            user_secret = ""
            pass_secret = ""
            try:
                pyperclip.copy("")
            except Exception:
                pass
