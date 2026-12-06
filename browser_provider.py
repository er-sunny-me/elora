"""Headed real-Chrome browser control and observability dashboard via agent-browser CLI."""
import json
import os
import re
import shutil
import socket
import subprocess
import time
from typing import Any, Callable, Dict, List, Optional


def find_agent_browser_exe() -> Optional[str]:
    for cand in ("agent-browser.cmd", "agent-browser.exe", "agent-browser"):
        found = shutil.which(cand)
        if found:
            return found
    npm_cmd = os.path.join(os.environ.get("APPDATA", ""), "npm", "agent-browser.cmd")
    if npm_cmd and os.path.isfile(npm_cmd):
        return npm_cmd
    return None


def find_real_chrome_exe() -> Optional[str]:
    candidates = [
        os.path.join(os.environ.get("PROGRAMFILES", r"C:\Program Files"), r"Google\Chrome\Application\chrome.exe"),
        os.path.join(os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)"), r"Google\Chrome\Application\chrome.exe"),
        os.path.join(os.environ.get("LOCALAPPDATA", ""), r"Google\Chrome\Application\chrome.exe"),
    ]
    for path in candidates:
        if path and os.path.isfile(path):
            return path
    which_chrome = shutil.which("chrome") or shutil.which("chrome.exe")
    return which_chrome


def get_chrome_user_data_dir() -> str:
    return os.path.join(os.environ.get("LOCALAPPDATA", ""), "Google", "Chrome", "User Data")


def _profile_slug(profile_id: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", (profile_id or "default").strip().lower()).strip("-")
    return slug or "default"


def read_chrome_local_state(user_data_dir: Optional[str] = None) -> Dict[str, Any]:
    """Read Chrome Local State to discover profiles and the active main (last_used) profile."""
    base_dir = user_data_dir or get_chrome_user_data_dir()
    local_state_path = os.path.join(base_dir, "Local State")
    profiles: List[Dict[str, Any]] = []
    main_profile = "Default"
    if not os.path.isfile(local_state_path):
        return {"mainProfile": main_profile, "profiles": profiles}
    try:
        with open(local_state_path, "r", encoding="utf-8", errors="replace") as f:
            raw = json.load(f)
        prof_section = raw.get("profile") if isinstance(raw, dict) else {}
        if not isinstance(prof_section, dict):
            prof_section = {}
        info_cache = prof_section.get("info_cache") if isinstance(prof_section.get("info_cache"), dict) else {}
        last_used = str(prof_section.get("last_used") or "").strip()
        if last_used and (not info_cache or last_used in info_cache):
            main_profile = last_used
        elif "Default" in info_cache:
            main_profile = "Default"
        elif info_cache:
            main_profile = next(iter(info_cache.keys()))

        for pid, meta in info_cache.items():
            if not isinstance(meta, dict):
                meta = {}
            name = str(meta.get("name") or pid).strip()
            email = str(meta.get("user_name") or "").strip()
            is_main = pid == main_profile
            tag = " [Main]" if is_main else ""
            if email:
                label = f"{pid} ({name} • {email}){tag}"
            else:
                label = f"{pid} ({name}){tag}"
            profiles.append(
                {
                    "id": pid,
                    "name": name,
                    "email": email,
                    "label": label,
                    "isMain": is_main,
                }
            )
    except Exception:
        pass
    return {"mainProfile": main_profile, "profiles": profiles}


def _normalize_ref(target: str) -> str:
    t = (target or "").strip()
    if not t:
        return ""
    if t.startswith("@"):
        return t
    # Map bare e1 / e12 ref IDs to @e1 / @e12
    if len(t) >= 2 and t[0].lower() == "e" and t[1:].isdigit():
        return f"@{t.lower()}"
    return t


class BrowserProvider:
    DASHBOARD_URL = "http://127.0.0.1:4848"

    def __init__(
        self,
        profile_getter: Optional[Callable[[], str]] = None,
        headed_getter: Optional[Callable[[], bool]] = None,
        session_name: str = "rose-chrome",
    ):
        self.profile_getter = profile_getter or (lambda: "auto")
        self.headed_getter = headed_getter or (lambda: True)
        self.session_name = session_name
        self.executable = find_agent_browser_exe()
        self.chrome_exe = find_real_chrome_exe()
        self.dashboard_running = False
        self._active_sessions: set[str] = set()
        self._last_session_name: Optional[str] = None
        self._cdp_profile: Optional[str] = None

    def is_available(self) -> bool:
        if not self.executable:
            self.executable = find_agent_browser_exe()
        return bool(self.executable)

    @staticmethod
    def _has_cdp_chrome(port: int = 9222) -> bool:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.15):
                return True
        except Exception:
            return False

    @staticmethod
    def _has_real_chrome_devtools(user_data_dir: Optional[str] = None) -> bool:
        """Return True if user enabled chrome://inspect/#remote-debugging in real Chrome."""
        base_dir = user_data_dir or get_chrome_user_data_dir()
        port_file = os.path.join(base_dir, "DevToolsActivePort")
        if not os.path.isfile(port_file):
            return False
        try:
            with open(port_file, "r", encoding="utf-8", errors="replace") as f:
                first_line = f.readline().strip()
            port = int(first_line)
            if port <= 0:
                return False
            with socket.create_connection(("127.0.0.1", port), timeout=0.15):
                return True
        except Exception:
            return False

    def get_main_profile_id(self) -> str:
        info = read_chrome_local_state()
        return str(info.get("mainProfile") or "Default")

    def resolve_profile(self, query: Optional[str] = None) -> str:
        """Resolve 'auto'/'main', profile ID, display name, or email to a Chrome profile directory ID."""
        raw = (query or "").strip()
        info = read_chrome_local_state()
        main_id = str(info.get("mainProfile") or "Default")
        profiles = list(info.get("profiles") or [])
        if not profiles:
            profiles = self._list_cli_profiles()

        lowered = raw.lower()
        if not raw or lowered in ("auto", "main", "primary", "last_used", "default_main"):
            return main_id

        # Direct custom path passed intentionally
        if os.path.isdir(raw):
            return raw

        for p in profiles:
            if p["id"].lower() == lowered:
                return p["id"]
        for p in profiles:
            if str(p.get("name", "")).lower() == lowered or str(p.get("email", "")).lower() == lowered:
                return p["id"]
        for p in profiles:
            hay = f"{p.get('id', '')} {p.get('name', '')} {p.get('email', '')} {p.get('label', '')}".lower()
            if lowered in hay:
                return p["id"]
        return raw

    def _effective_profile(self) -> str:
        return self.resolve_profile(self.profile_getter())

    def _session_for_profile(self, profile_id: Optional[str] = None) -> str:
        prof = profile_id or self._effective_profile()
        base = self.session_name or "rose-chrome"
        if self._has_real_chrome_devtools():
            return f"{base}-live"
        return f"{base}-{_profile_slug(prof)}"

    def _should_auto_connect(self, profile_id: str) -> bool:
        if self._has_real_chrome_devtools():
            return True
        if self._has_cdp_chrome(9222):
            if self._cdp_profile is None or self._cdp_profile == profile_id:
                return True
        return False

    def is_cdp_attached(self, profile_id: Optional[str] = None) -> bool:
        return self._should_auto_connect(profile_id or self._effective_profile())

    @staticmethod
    def _is_real_chrome_running() -> bool:
        """Return True if a real Chrome browser process (not an agent-browser temp clone) is open."""
        try:
            import psutil

            for p in psutil.process_iter(["name", "cmdline"]):
                if (p.info.get("name") or "").lower() != "chrome.exe":
                    continue
                cmd = " ".join(p.info.get("cmdline") or [])
                if "--type=" in cmd or "agent-browser-profile-" in cmd:
                    continue
                return True
        except Exception:
            pass
        return False

    def should_use_same_chrome_direct(self, profile_id: Optional[str] = None) -> bool:
        """Prefer the user's real signed-in Chrome window instead of spawning a cloned logged-out Temp window."""
        prof = profile_id or self._effective_profile()
        if self.is_cdp_attached(prof):
            return False
        if not self.chrome_exe:
            return False
        real_profile_dir = os.path.join(get_chrome_user_data_dir(), prof)
        return self._is_real_chrome_running() or os.path.isdir(real_profile_dir)

    def _base_flags(
        self,
        include_session: bool = True,
        profile_override: Optional[str] = None,
        session_override: Optional[str] = None,
    ) -> List[str]:
        flags: List[str] = ["--json"]
        if include_session:
            prof = self.resolve_profile(profile_override) if profile_override else self._effective_profile()
            sess = session_override or self._session_for_profile(prof)
            self._last_session_name = sess
            self._active_sessions.add(sess)
            flags.extend(["--session", sess])
            if self._should_auto_connect(prof):
                flags.append("--auto-connect")
                return flags
            flags.append("--restore")
            if self.headed_getter():
                flags.append("--headed")
            if self.chrome_exe:
                flags.extend(["--executable-path", self.chrome_exe])
            if prof:
                flags.extend(["--profile", prof])
        return flags

    def _run(
        self,
        args: List[str],
        include_session: bool = True,
        timeout: int = 35,
        session_override: Optional[str] = None,
        profile_override: Optional[str] = None,
    ) -> Dict[str, Any]:
        if not self.is_available():
            return {"ok": False, "error": "agent-browser CLI not installed."}
        cmd = [
            str(self.executable),
            *self._base_flags(
                include_session=include_session,
                profile_override=profile_override,
                session_override=session_override,
            ),
            *args,
        ]
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
            raw_out = (proc.stdout or "").strip()
            if raw_out:
                try:
                    try:
                        parsed = json.loads(raw_out)
                    except ValueError:
                        # CLI may emit literal control chars inside strings.
                        parsed = json.loads(raw_out, strict=False)
                    if isinstance(parsed, dict) and "success" in parsed:
                        if parsed.get("success"):
                            return {"ok": True, "provider": "agent-browser", "data": parsed.get("data") or {}}
                        err = parsed.get("error") or proc.stderr.strip() or "agent-browser error"
                        return {"ok": False, "provider": "agent-browser", "error": str(err)}
                except ValueError:
                    pass
            if proc.returncode == 0:
                return {"ok": True, "provider": "agent-browser", "stdout": raw_out[:6000]}
            return {
                "ok": False,
                "provider": "agent-browser",
                "error": (proc.stderr or raw_out or f"Exit code {proc.returncode}").strip()[:1000],
            }
        except Exception as e:
            return {"ok": False, "provider": "agent-browser", "error": str(e)}

    def start_dashboard(self, port: int = 4848) -> Dict[str, Any]:
        if not self.is_available():
            return {"ok": False, "error": "agent-browser CLI not found"}
        res = self._run(["dashboard", "start", "--port", str(port)], include_session=False, timeout=15)
        if res.get("ok"):
            self.dashboard_running = True
            res["url"] = f"http://127.0.0.1:{port}"
        return res

    def stop_dashboard(self) -> Dict[str, Any]:
        res = self._run(["dashboard", "stop"], include_session=False, timeout=10)
        self.dashboard_running = False
        return res

    def _list_cli_profiles(self) -> List[Dict[str, Any]]:
        if not self.is_available():
            return []
        try:
            proc = subprocess.run(
                [str(self.executable), "profiles"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=10,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
            out: List[Dict[str, Any]] = []
            for line in (proc.stdout or "").splitlines():
                s = line.strip()
                if not s or s.startswith("Chrome profiles"):
                    continue
                if "(" in s and s.endswith(")"):
                    id_part, label_part = s.rsplit("(", 1)
                    pid = id_part.strip()
                    name = label_part[:-1].strip()
                    if pid:
                        out.append({"id": pid, "name": name, "email": "", "label": f"{pid} ({name})", "isMain": pid == "Default"})
            return out
        except Exception:
            return []

    def list_profiles(self) -> List[Dict[str, Any]]:
        info = read_chrome_local_state()
        local_profiles = list(info.get("profiles") or [])
        if local_profiles:
            return local_profiles
        return self._list_cli_profiles()

    def get_profile_status(self) -> Dict[str, Any]:
        profiles = self.list_profiles()
        selected_raw = (self.profile_getter() or "auto").strip()
        active_id = self.resolve_profile(selected_raw)
        main_id = self.get_main_profile_id()
        active_meta = next((p for p in profiles if p["id"] == active_id), None)
        return {
            "selectedSetting": selected_raw or "auto",
            "activeProfile": active_id,
            "activeLabel": active_meta["label"] if active_meta else active_id,
            "mainProfile": main_id,
            "realChromeSyncEnabled": self._has_real_chrome_devtools(),
            "cdpPort9222Connected": self._has_cdp_chrome(9222),
            "cdpProfile": self._cdp_profile,
            "profiles": profiles,
        }

    def open_url(self, url: str) -> Dict[str, Any]:
        target = (url or "").strip()
        if not target:
            return {"ok": False, "error": "URL is required."}
        if not target.startswith(("http://", "https://", "chrome://")):
            target = "https://" + target
        prof = self._effective_profile()
        if self.should_use_same_chrome_direct(prof):
            opened = self.open_in_real_chrome(profile=prof, url=target)
            if not opened.get("ok"):
                return opened
            time.sleep(1.0)
            return {
                "ok": True,
                "provider": "real-chrome-same-window",
                "sameWindow": True,
                "cdpAttached": False,
                "profile": prof,
                "url": target,
                "note": "Opened directly inside your active signed-in Chrome window (no extra browser opened).",
            }
        res = self._run(["open", target], timeout=40)
        if not res.get("ok"):
            return res
        data = res.get("data") or {}
        snap = self.snapshot(interactive=True, compact=True)
        return {
            "ok": True,
            "provider": "agent-browser",
            "headed": self.headed_getter(),
            "chrome": self.chrome_exe or "default",
            "profile": prof,
            "realChromeConnected": self._has_real_chrome_devtools(),
            "url": data.get("url", target),
            "title": data.get("title", ""),
            "snapshot": snap.get("snapshot", ""),
            "refs": snap.get("refs", {}),
        }

    def snapshot(self, interactive: bool = True, compact: bool = True) -> Dict[str, Any]:
        args = ["snapshot"]
        if interactive:
            args.append("-i")
        if compact:
            args.append("-c")
        res = self._run(args, timeout=25)
        if not res.get("ok"):
            return res
        data = res.get("data") or {}
        return {
            "ok": True,
            "provider": "agent-browser",
            "origin": data.get("origin", ""),
            "snapshot": str(data.get("snapshot") or "")[:9000],
            "refs": data.get("refs") or {},
        }

    def click(self, target: str) -> Dict[str, Any]:
        ref = _normalize_ref(target)
        if not ref:
            return {"ok": False, "error": "Target element ref or selector required."}
        res = self._run(["click", ref], timeout=25)
        if not res.get("ok"):
            return res
        snap = self.snapshot(interactive=True, compact=True)
        return {
            "ok": True,
            "provider": "agent-browser",
            "clicked": ref,
            "snapshot": snap.get("snapshot", ""),
            "refs": snap.get("refs", {}),
        }

    def fill(self, target: str, text: str, submit: bool = False) -> Dict[str, Any]:
        ref = _normalize_ref(target)
        if not ref:
            return {"ok": False, "error": "Target input ref or selector required."}
        res = self._run(["fill", ref, text], timeout=25)
        if not res.get("ok"):
            return res
        if submit:
            self._run(["press", "Enter"], timeout=15)
        snap = self.snapshot(interactive=True, compact=True)
        return {
            "ok": True,
            "provider": "agent-browser",
            "filled": ref,
            "submitted": submit,
            "snapshot": snap.get("snapshot", ""),
            "refs": snap.get("refs", {}),
        }

    def press(self, key: str) -> Dict[str, Any]:
        clean = (key or "").strip()
        if not clean:
            return {"ok": False, "error": "Key name is required."}
        return self._run(["press", clean], timeout=15)

    def scroll(self, direction: str = "down", pixels: int = 600) -> Dict[str, Any]:
        d = (direction or "down").strip().lower()
        if d not in ("up", "down", "left", "right"):
            d = "down"
        px = max(100, min(5000, int(pixels or 600)))
        res = self._run(["scroll", d, str(px)], timeout=15)
        if not res.get("ok"):
            return res
        return self.snapshot(interactive=True, compact=True)

    def get_text(self, target: str = "body", max_chars: int = 12000) -> Dict[str, Any]:
        ref = _normalize_ref(target) or "body"
        res = self._run(["get", "text", ref], timeout=25)
        if not res.get("ok"):
            if ref == "body":
                snap = self.snapshot(interactive=False, compact=True)
                snap_text = str(snap.get("snapshot") or "").strip()
                if snap.get("ok") and snap_text:
                    return {
                        "ok": True,
                        "provider": "agent-browser-snapshot",
                        "target": ref,
                        "text": snap_text[:max_chars],
                    }
            return res
        data = res.get("data") or {}
        text = str(data.get("text") or res.get("stdout") or "")
        return {
            "ok": True,
            "provider": "agent-browser",
            "target": ref,
            "text": text[:max_chars],
        }

    def wait(self, target_or_ms: str) -> Dict[str, Any]:
        arg = str(target_or_ms or "2000").strip()
        res = self._run(["wait", arg], timeout=35)
        if not res.get("ok"):
            return res
        snap = self.snapshot(interactive=True, compact=True)
        return {
            "ok": True,
            "provider": "agent-browser",
            "waited": arg,
            "snapshot": snap.get("snapshot", ""),
            "refs": snap.get("refs", {}),
        }

    def tabs(self, action: str = "list", value: str = "") -> Dict[str, Any]:
        act = (action or "list").strip().lower()
        if act == "list":
            return self._run(["tab"], timeout=15)
        if act == "new":
            args = ["tab", "new"]
            if value.strip():
                args.append(value.strip())
            return self._run(args, timeout=25)
        if act == "close":
            return self._run(["tab", "close"], timeout=15)
        if act in ("switch", "select") and value.strip():
            return self._run(["tab", value.strip()], timeout=15)
        return {"ok": False, "error": f"Unknown tab action: {act}"}

    def close(self) -> Dict[str, Any]:
        sess = self._last_session_name or self._session_for_profile()
        res = self._run(["close"], timeout=15, session_override=sess)
        self._active_sessions.discard(sess)
        if self._last_session_name == sess:
            self._last_session_name = None
        return res

    def close_all_sessions(self) -> Dict[str, Any]:
        """Close any active managed agent-browser sessions so profile switches take effect immediately."""
        closed: List[str] = []
        targets = list(self._active_sessions)
        if not targets and self.session_name:
            targets = [self.session_name]
        for sess in targets:
            try:
                if self.is_available():
                    subprocess.run(
                        [str(self.executable), "--json", "--session", sess, "close"],
                        capture_output=True,
                        text=True,
                        timeout=10,
                        creationflags=subprocess.CREATE_NO_WINDOW,
                    )
                closed.append(sess)
            except Exception:
                pass
            self._active_sessions.discard(sess)
        self._last_session_name = None
        return {"ok": True, "closedSessions": closed}

    def open_in_real_chrome(self, profile: Optional[str] = None, url: str = "") -> Dict[str, Any]:
        """Open a tab/window directly in Google Chrome using the chosen Chrome User Data profile."""
        if not self.chrome_exe:
            return {"ok": False, "error": "Google Chrome executable not found."}
        prof = self.resolve_profile(profile) if profile else self._effective_profile()
        cmd = [self.chrome_exe, f"--profile-directory={prof}", "--no-first-run"]
        if url.strip():
            cmd.append(url.strip())
        try:
            subprocess.Popen(cmd)
            return {"ok": True, "profile": prof, "url": url.strip() or None}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    def launch_real_chrome_sync_page(self, profile: Optional[str] = None) -> Dict[str, Any]:
        """Open chrome://inspect/#remote-debugging in real Chrome so user can toggle 1-click live attach."""
        return self.open_in_real_chrome(profile=profile, url="chrome://inspect/#remote-debugging")

    def switch_profile(
        self,
        profile_query: str,
        persist_callback: Optional[Callable[[str], None]] = None,
        reopen_url: str = "",
        open_in_real_chrome: bool = False,
    ) -> Dict[str, Any]:
        """Switch active Chrome profile cleanly, resetting any prior session and optionally reopening a URL."""
        raw = (profile_query or "").strip()
        if not raw:
            return {"ok": False, "error": "Profile name or ID is required."}
        profiles = self.list_profiles()
        target_id = self.resolve_profile(raw)
        valid_ids = {p["id"] for p in profiles}
        if profiles and target_id not in valid_ids and not os.path.isdir(target_id):
            return {
                "ok": False,
                "error": f"Chrome profile '{raw}' not found.",
                "availableProfiles": profiles,
            }

        self.close_all_sessions()
        if persist_callback is not None:
            persist_callback(target_id)

        real_res = None
        if open_in_real_chrome or self._has_real_chrome_devtools():
            real_res = self.open_in_real_chrome(profile=target_id, url=reopen_url)

        opened_res = None
        if reopen_url and not open_in_real_chrome:
            opened_res = self.open_url(reopen_url)

        meta = next((p for p in profiles if p["id"] == target_id), None)
        return {
            "ok": True,
            "profile": target_id,
            "profileLabel": meta["label"] if meta else target_id,
            "isMain": bool(meta.get("isMain")) if meta else (target_id == self.get_main_profile_id()),
            "realChromeSyncEnabled": self._has_real_chrome_devtools(),
            "opened": opened_res,
            "realChromeOpened": real_res,
            "availableProfiles": profiles,
        }

    def launch_real_chrome_cdp(self, port: int = 9222, profile: Optional[str] = None) -> Dict[str, Any]:
        prof = self.resolve_profile(profile) if profile else self._effective_profile()
        if self._has_cdp_chrome(port):
            if self._cdp_profile == prof:
                return {"ok": True, "alreadyRunning": True, "port": port, "profile": prof}
        if not self.chrome_exe:
            return {"ok": False, "error": "Google Chrome executable not found."}
        base_cdp_root = os.path.join(os.environ.get("LOCALAPPDATA", ""), "Google", "Chrome", "RoseCdpProfile")
        user_data = os.path.join(base_cdp_root, _profile_slug(prof))
        os.makedirs(user_data, exist_ok=True)
        # Seed non-locked metadata (Bookmarks, Preferences) on first init so bookmarks carry over.
        src_profile = os.path.join(get_chrome_user_data_dir(), prof)
        dst_default = os.path.join(user_data, "Default")
        if os.path.isdir(src_profile):
            os.makedirs(dst_default, exist_ok=True)
            for fname in ("Bookmarks", "Preferences", "Secure Preferences"):
                src_file = os.path.join(src_profile, fname)
                dst_file = os.path.join(dst_default, fname)
                if os.path.isfile(src_file) and not os.path.exists(dst_file):
                    try:
                        shutil.copy2(src_file, dst_file)
                    except Exception:
                        pass
        try:
            self._cdp_profile = prof
            subprocess.Popen(
                [
                    self.chrome_exe,
                    f"--remote-debugging-port={port}",
                    f"--user-data-dir={user_data}",
                    "--no-first-run",
                    "--no-default-browser-check",
                ]
            )
            return {"ok": True, "alreadyRunning": False, "port": port, "profile": prof, "userDataDir": user_data}
        except Exception as e:
            return {"ok": False, "error": str(e)}
