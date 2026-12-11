"""Headed real-Chrome browser control and observability dashboard via agent-browser CLI."""
import json
import os
import re
import shutil
import socket
import subprocess
import time
import urllib.parse
from typing import Any, Callable, Dict, List, Optional, Tuple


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


_SITE_TITLE_HINTS = {
    "studio.youtube.com": ("youtube studio", "channel dashboard", "channel content", "video details"),
    "youtube.com": ("youtube",),
    "github.com": ("github",),
    "mail.google.com": ("gmail",),
    "drive.google.com": ("google drive",),
    "docs.google.com": ("google docs",),
    "keep.google.com": ("google keep",),
    "instagram.com": ("instagram",),
    "discord.com": ("discord",),
    "web.whatsapp.com": ("whatsapp",),
    "chatgpt.com": ("chatgpt",),
}


def _parse_url_parts(url: str) -> Tuple[str, str, str]:
    raw = (url or "").strip()
    if not raw:
        return "", "", ""
    cand = raw if raw.startswith(("http://", "https://", "chrome://")) else f"https://{raw}"
    try:
        parsed = urllib.parse.urlparse(cand)
        host = (parsed.netloc or "").lower().split(":")[0]
        if host.startswith("www."):
            host = host[4:]
        elif host.startswith("m."):
            host = host[2:]
        path = (parsed.path or "").rstrip("/")
        norm = f"{host}{path}"
        if parsed.query:
            norm += f"?{parsed.query}"
        return norm, host, path
    except Exception:
        low = raw.lower().rstrip("/")
        return low, low, ""


def _tab_matches_target(target_url: str, tab_title: str = "", tab_url: str = "") -> bool:
    """Return True when an open Chrome tab already serves `target_url`."""
    t_norm, t_host, t_path = _parse_url_parts(target_url)
    if not t_host:
        return False
    a_norm, a_host, _a_path = _parse_url_parts(tab_url)
    if a_norm and t_norm:
        if a_norm == t_norm:
            return True
        if a_host == t_host and not t_path:
            return True
        if t_path and a_norm.startswith(t_norm):
            return True
        if a_host != t_host:
            return False
    low_title = (tab_title or "").lower()
    if not low_title:
        return False
    # Exact host match only — never let studio.youtube.com fall back onto generic youtube.com hints.
    if t_host in _SITE_TITLE_HINTS:
        return any(h in low_title for h in _SITE_TITLE_HINTS[t_host])
    # Generic second-level domain match when navigating to a site root
    if not t_path:
        parts = [p for p in t_host.split(".") if p and p not in ("www", "app", "web", "m")]
        main_tok = parts[-2] if len(parts) >= 2 else (parts[0] if parts else "")
        if len(main_tok) >= 4 and main_tok in low_title:
            return True
    return False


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
        self._recent_opened_urls: Dict[str, float] = {}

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

    def _find_real_chrome_hwnds(self) -> List[int]:
        """Return visible top-level HWNDs belonging to the user's real Google Chrome."""
        hwnds: List[int] = []
        try:
            import ctypes
            import psutil

            chrome_pids = set()
            for p in psutil.process_iter(["pid", "name", "cmdline"]):
                if (p.info.get("name") or "").lower() != "chrome.exe":
                    continue
                cmd = " ".join(p.info.get("cmdline") or [])
                if "--type=" in cmd or "agent-browser-profile-" in cmd:
                    continue
                chrome_pids.add(int(p.info["pid"]))
            if not chrome_pids:
                return []

            user32 = ctypes.windll.user32
            fg = user32.GetForegroundWindow()
            found: List[int] = []

            @ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
            def _enum_cb(hwnd, _lp):
                if user32.IsWindowVisible(hwnd) and not user32.IsIconic(hwnd):
                    pid = ctypes.c_uint()
                    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                    if pid.value in chrome_pids:
                        buf = ctypes.create_unicode_buffer(256)
                        user32.GetWindowTextW(hwnd, buf, 256)
                        if buf.value.strip():
                            found.append(int(hwnd))
                return True

            user32.EnumWindows(_enum_cb, 0)
            if fg in found:
                found.remove(fg)
                found.insert(0, fg)
            hwnds = found
        except Exception:
            pass
        return hwnds

    def list_real_chrome_tabs(self) -> Dict[str, Any]:
        """Inspect all open Chrome tabs and active address-bar URL via native UIA FindAll."""
        hwnds = self._find_real_chrome_hwnds()
        if not hwnds:
            return {"ok": False, "tabs": [], "activeUrl": "", "activeTitle": ""}
        try:
            import comtypes.client
            import uiautomation as auto

            tabs: List[Dict[str, Any]] = []
            seen_tabs: set[Tuple[int, str, int]] = set()
            active_url = ""
            active_title = ""
            with auto.UIAutomationInitializerInThread():
                library = comtypes.client.GetModule("UIAutomationCore.dll")
                client = comtypes.client.CreateObject(
                    "{ff48dba4-60ef-4201-aa87-54103eef594e}",
                    interface=library.IUIAutomation,
                )
                tab_cond = client.CreatePropertyCondition(30003, 50019)   # UIA_ControlTypePropertyId == TabItem
                edit_cond = client.CreatePropertyCondition(30003, 50004)  # UIA_ControlTypePropertyId == Edit

                for hwnd in hwnds[:2]:
                    win = auto.ControlFromHandle(hwnd)
                    root = client.ElementFromHandle(hwnd)
                    if not win or not root:
                        continue
                    if not active_title:
                        active_title = (win.Name or "").strip()

                    tab_matches = root.FindAll(library.TreeScope_Descendants, tab_cond)
                    for i in range(min(40, tab_matches.Length)):
                        try:
                            ctrl = auto.Control.CreateControlFromElement(tab_matches.GetElement(i))
                            title = (ctrl.Name or "").strip()
                            if not title:
                                continue
                            sel = False
                            try:
                                pat = ctrl.GetPattern(auto.PatternId.SelectionItemPattern)
                                sel = bool(pat and pat.IsSelected)
                            except Exception:
                                pass
                            rect = getattr(ctrl, "BoundingRectangle", None)
                            cx = (rect.left + rect.right) // 2 if rect and rect.width() > 0 else None
                            cy = (rect.top + rect.bottom) // 2 if rect and rect.height() > 0 else None
                            dedup = (hwnd, title, cx or -1)
                            if dedup in seen_tabs:
                                continue
                            seen_tabs.add(dedup)
                            tabs.append(
                                {
                                    "index": len(tabs) + 1,
                                    "title": title,
                                    "active": sel,
                                    "hwnd": hwnd,
                                    "center": [cx, cy] if cx is not None else None,
                                }
                            )
                        except Exception:
                            continue

                    if not active_url:
                        edit_matches = root.FindAll(library.TreeScope_Descendants, edit_cond)
                        for i in range(min(12, edit_matches.Length)):
                            try:
                                ctrl = auto.Control.CreateControlFromElement(edit_matches.GetElement(i))
                                cname = (ctrl.Name or "").lower()
                                if "address" in cname or "search bar" in cname or "omnibox" in cname:
                                    vpat = ctrl.GetPattern(auto.PatternId.ValuePattern)
                                    if vpat and vpat.Value:
                                        active_url = str(vpat.Value).strip()
                                        break
                            except Exception:
                                continue
            return {"ok": True, "tabs": tabs, "activeUrl": active_url, "activeTitle": active_title}
        except Exception:
            return {"ok": False, "tabs": [], "activeUrl": "", "activeTitle": ""}

    @staticmethod
    def _match_tab_query(query: str, tabs: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
        """Match a tab by index, substring, domain/URL, or significant keyword overlap."""
        q = (query or "").strip()
        if not q or not tabs:
            return None
        if q.isdigit():
            idx = int(q)
            hit = next((t for t in tabs if t["index"] == idx), None)
            if hit is not None:
                return hit
        ql = q.lower()
        hit = next((t for t in tabs if ql in t["title"].lower()), None)
        if hit is not None:
            return hit
        if "." in q or "/" in q or q.startswith("http"):
            hit = next((t for t in tabs if _tab_matches_target(q, t["title"])), None)
            if hit is not None:
                return hit
        # Token overlap handles aliases like "YouTube Creator Studio" -> "Channel dashboard - YouTube Studio"
        filler = {"tab", "page", "chrome", "google", "the", "open", "creator", "app", "website", "site"}
        q_tokens = [tok for tok in re.findall(r"[a-z0-9]+", ql) if len(tok) >= 3 and tok not in filler]
        if q_tokens:
            best_score = 0.0
            best_tab = None
            for t in tabs:
                tl = t["title"].lower()
                matched = sum(1 for tok in q_tokens if tok in tl)
                if matched == len(q_tokens) or (len(q_tokens) >= 2 and matched >= 2):
                    score = matched / len(q_tokens)
                    if score > best_score:
                        best_score = score
                        best_tab = t
            if best_tab is not None:
                return best_tab
        return None

    def switch_real_chrome_tab(self, query: str) -> Dict[str, Any]:
        """Switch to an existing real Chrome tab by index, title/keyword match, or target URL."""
        q = (query or "").strip()
        if not q:
            return {"ok": False, "error": "Tab title, URL, or index is required."}
        info = self.list_real_chrome_tabs()
        tabs = info.get("tabs") or []
        if not tabs:
            return {"ok": False, "error": "Could not inspect open Chrome tabs via UIA."}

        match = self._match_tab_query(q, tabs)
        if match is None:
            return {
                "ok": False,
                "error": f"No open Chrome tab matches '{q}'.",
                "tabs": [{"index": t["index"], "title": t["title"], "active": t["active"]} for t in tabs],
            }

        try:
            import ctypes
            import comtypes.client
            import pyautogui
            import uiautomation as auto

            hwnd = int(match["hwnd"])
            u32 = ctypes.windll.user32
            # Only restore if minimized — calling SW_RESTORE on a maximized window shrinks it!
            if u32.IsIconic(hwnd):
                u32.ShowWindow(hwnd, 9)
            u32.SetForegroundWindow(hwnd)
            selected = False
            with auto.UIAutomationInitializerInThread():
                library = comtypes.client.GetModule("UIAutomationCore.dll")
                client = comtypes.client.CreateObject(
                    "{ff48dba4-60ef-4201-aa87-54103eef594e}",
                    interface=library.IUIAutomation,
                )
                root = client.ElementFromHandle(hwnd)
                if root:
                    tab_cond = client.CreatePropertyCondition(30003, 50019)
                    tab_matches = root.FindAll(library.TreeScope_Descendants, tab_cond)
                    for i in range(min(40, tab_matches.Length)):
                        try:
                            ctrl = auto.Control.CreateControlFromElement(tab_matches.GetElement(i))
                            if (ctrl.Name or "").strip() != match["title"]:
                                continue
                            pat = ctrl.GetPattern(auto.PatternId.SelectionItemPattern)
                            if pat:
                                pat.Select(waitTime=0)
                                selected = True
                                break
                            inv = ctrl.GetPattern(auto.PatternId.InvokePattern)
                            if inv:
                                inv.Invoke(waitTime=0)
                                selected = True
                                break
                        except Exception:
                            continue
            if not selected and match.get("center"):
                pyautogui.click(match["center"][0], match["center"][1])
                selected = True
            time.sleep(0.25)
            after = self.list_real_chrome_tabs()
            return {
                "ok": selected,
                "switched": selected,
                "provider": "real-chrome-same-window",
                "sameWindow": True,
                "title": match["title"],
                "activeUrl": after.get("activeUrl", ""),
                "tabs": [{"index": t["index"], "title": t["title"], "active": t["active"]} for t in (after.get("tabs") or [])],
            }
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def open_url(self, url: str, new_tab: bool = False) -> Dict[str, Any]:
        target = (url or "").strip()
        if not target:
            return {"ok": False, "error": "URL is required."}
        if not target.startswith(("http://", "https://", "chrome://")):
            target = "https://" + target
        prof = self._effective_profile()
        norm_key, host_key, path_key = _parse_url_parts(target)
        if self.should_use_same_chrome_direct(prof):
            if not new_tab:
                tab_info = self.list_real_chrome_tabs()
                tabs = tab_info.get("tabs") or []
                active_url = str(tab_info.get("activeUrl") or "")
                active_tab = next((t for t in tabs if t.get("active")), None)
                if _tab_matches_target(target, (active_tab or {}).get("title", tab_info.get("activeTitle", "")), active_url):
                    return {
                        "ok": True,
                        "provider": "real-chrome-same-window",
                        "sameWindow": True,
                        "cdpAttached": False,
                        "reusedExistingTab": True,
                        "alreadyActive": True,
                        "profile": prof,
                        "url": active_url or target,
                        "activeTitle": (active_tab or {}).get("title") or tab_info.get("activeTitle", ""),
                        "tabs": [{"index": t["index"], "title": t["title"], "active": t["active"]} for t in tabs],
                        "note": "Reused the already-active Chrome tab instead of opening a duplicate tab.",
                    }
                matched_tab = next((t for t in tabs if _tab_matches_target(target, t.get("title", ""))), None)
                if matched_tab:
                    sw = self.switch_real_chrome_tab(matched_tab["title"])
                    if sw.get("ok"):
                        return {
                            "ok": True,
                            "provider": "real-chrome-same-window",
                            "sameWindow": True,
                            "cdpAttached": False,
                            "reusedExistingTab": True,
                            "profile": prof,
                            "url": sw.get("activeUrl") or target,
                            "activeTitle": matched_tab["title"],
                            "tabs": sw.get("tabs", []),
                            "note": f"Switched to existing Chrome tab '{matched_tab['title']}' instead of opening a new tab.",
                        }
                # Anti-spam fallback when UIA couldn't inspect Chrome tabs: avoid re-opening the exact same URL/root host within 15s
                dedup_key = host_key if (host_key and not path_key) else norm_key
                now_ts = time.monotonic()
                prev_ts = self._recent_opened_urls.get(dedup_key, 0.0)
                if dedup_key and (now_ts - prev_ts) < 15.0:
                    return {
                        "ok": True,
                        "provider": "real-chrome-same-window",
                        "sameWindow": True,
                        "cdpAttached": False,
                        "reusedExistingTab": True,
                        "antiSpamGuard": True,
                        "profile": prof,
                        "url": target,
                        "note": "This site was just opened — reusing existing Chrome tab instead of spawning duplicate tabs.",
                    }
            opened = self.open_in_real_chrome(profile=prof, url=target)
            if not opened.get("ok"):
                return opened
            dedup_key = host_key if (host_key and not path_key) else norm_key
            if dedup_key:
                self._recent_opened_urls[dedup_key] = time.monotonic()
            time.sleep(1.0)
            after_tabs = self.list_real_chrome_tabs()
            out: Dict[str, Any] = {
                "ok": True,
                "provider": "real-chrome-same-window",
                "sameWindow": True,
                "cdpAttached": False,
                "profile": prof,
                "url": after_tabs.get("activeUrl") or target,
                "note": "Opened directly inside your active signed-in Chrome window (no extra browser opened).",
            }
            if after_tabs.get("tabs"):
                out["tabs"] = [{"index": t["index"], "title": t["title"], "active": t["active"]} for t in after_tabs["tabs"]]
            return out
        # CDP / agent-browser mode: reuse existing tab when possible unless new_tab=True
        if not new_tab:
            try:
                tab_res = self.tabs("list")
                tab_data = tab_res.get("data") if isinstance(tab_res.get("data"), dict) else {}
                cdp_tabs = tab_data.get("tabs") if isinstance(tab_data.get("tabs"), list) else []
                for idx, item in enumerate(cdp_tabs):
                    if isinstance(item, dict) and _tab_matches_target(target, str(item.get("title", "")), str(item.get("url", ""))):
                        t_idx = item.get("index", idx)
                        self._run(["tab", str(t_idx)], timeout=15)
                        snap = self.snapshot(interactive=True, compact=True)
                        return {
                            "ok": True,
                            "provider": "agent-browser",
                            "reusedExistingTab": True,
                            "profile": prof,
                            "url": item.get("url", target),
                            "title": item.get("title", ""),
                            "snapshot": snap.get("snapshot", ""),
                            "refs": snap.get("refs", {}),
                        }
            except Exception:
                pass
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

    def drag(self, target: str, to_target: str = "", dx: int = 0, dy: int = 0, value=None) -> Dict[str, Any]:
        # agent-browser CLI drag support is unverified in this repo; do not
        # invent a CLI verb. The extension bridge implements real drag.
        return {
            "ok": False,
            "verified": False,
            "doNotClaimDone": True,
            "provider": "agent-browser",
            "error": (
                "browser_drag needs the Rose Chrome extension bridge (pointer-sequence drag). "
                "With the extension disconnected, use drag_mouse with screen coordinates instead."
            ),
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
