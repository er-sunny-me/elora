import ctypes
from datetime import datetime
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time


LEVELS = ("ask", "balanced", "full_auto")
VALID_LEVELS = ("ask", "balanced", "full_auto", "full_access")
READ_ONLY = set("""get_screen_state read_screen_text list_open_windows list_directory read_file
get_system_status wait_seconds search_memory list_reminders research_brief web_search
fetch_webpage browser_snapshot browser_get_text browser_wait browser_list_profiles discover_pc_agents
inspect_user_intelligence list_projects_and_sessions vault_list_sites stop_voice_session
get_multi_agent_status get_agent_configuration search_workspace_rag use_skill
mcp_search_tools mcp_list_resources mcp_list_prompts""".split())
# NOTE: get_clipboard is deliberately NOT read-only-exempt (see
# needs_approval): a clipboard routinely holds copied passwords, OTPs and
# tokens, so reading it needs the same approval as any other sensitive read.
ROUTINE = set("""move_mouse scroll_screen focus_window control_volume media_control browser_scroll
save_memory set_user_profile toggle_reminder update_reminder run_reminder record_recommendation_outcome
configure_agent_settings manage_persona_memory power_control""".split())
FULL_AUTO_ALLOWED = set("""browser_click browser_drag browser_fill browser_press browser_tabs browser_switch_profile
browser_close click_coordinates click_element click_screen_text vision_click drag_mouse type_text press_hotkey
open_app call_pc_agent resume_project_session manage_goal correct_user_model set_clipboard
run_multi_agent manage_skills manage_mcp_plugins self_update""".split())

# Destructive actions: ALWAYS need explicit user approval at every level
# except full_access (where the user explicitly chose no popups at all).
# This also covers deletes hidden inside multi-action tools — e.g.
# manage_goal/correct_user_model with action="delete" used to be
# auto-allowed in full_auto just because the tool name was listed above.
DESTRUCTIVE_TOOLS = frozenset({"delete_memory", "delete_reminder", "delete_cron_job"})
DESTRUCTIVE_SUBACTIONS = {
    "manage_goal": frozenset({"delete"}),
    "correct_user_model": frozenset({"delete"}),
    "manage_skills": frozenset({"delete"}),
    "manage_mcp_plugins": frozenset({"remove"}),
    # Shutdown/restart kill unsaved work in every open app: always ask.
    # Sleep/cancel stay routine (recoverable, user asked by voice).
    "power_control": frozenset({"shutdown", "restart"}),
}


def is_destructive(name, args):
    """True when this call permanently deletes user data."""
    if name in DESTRUCTIVE_TOOLS:
        return True
    sub = DESTRUCTIVE_SUBACTIONS.get(name)
    if sub:
        action = str((args or {}).get("action", "") or "").strip().lower()
        return action in sub
    return False


# Files whose *contents* are secrets even though reading them is a
# "read-only" action: .env files, this app's own settings/memory stores,
# SSH keys, credential stores. read_file on any of these needs explicit
# approval at every level except full_access (which the user chose
# precisely to get no popups). Plain workspace documents stay exempt.
_SENSITIVE_READ_BASENAMES = frozenset({
    "settings.json", "rose_memory.db", "credentials", "credentials.json",
    "service-account.json", "id_rsa", "id_ed25519", "id_ecdsa", "id_dsa",
    ".credentials", ".netrc",
})
_SENSITIVE_READ_SUFFIXES = (".pem", ".key", ".pfx", ".p12", ".kdbx", ".keytab")
_SENSITIVE_READ_MARKERS = ("/.rose_pc/", "/.gema_pc/", "/01_config/settings.json")


def is_sensitive_read_path(raw_path) -> bool:
    """True when a read_file target plausibly holds secrets."""
    p = str(raw_path or "").strip().strip('"').lower().replace("\\", "/")
    if not p:
        return False
    base = p.rstrip("/").rsplit("/", 1)[-1]
    if base in _SENSITIVE_READ_BASENAMES or base.startswith(".env"):
        return True
    if any(p.endswith(sfx) for sfx in _SENSITIVE_READ_SUFFIXES):
        return True
    return any(marker in p for marker in _SENSITIVE_READ_MARKERS)


SENSITIVE_ARG_KEYS = ("password", "token", "apiKey")
CONTENT_ARG_KEYS = ("text", "value", "content")


def sanitize_args(name, args):
    """Copy of args safe to show in a dialog preview or write to the audit
    log: secret keys removed, and free-text payloads dropped for
    fill/write tools (their content is never needed to review a decision)."""
    details = {k: v for k, v in (args or {}).items() if k not in SENSITIVE_ARG_KEYS}
    if name in ("browser_fill", "type_text", "set_clipboard", "write_file"):
        details = {k: v for k, v in details.items() if k not in CONTENT_ARG_KEYS}
    return details


def needs_approval(level, name, args):
    if level == "full_access":
        return False
    if is_destructive(name, args):
        return True
    # Sensitive reads are not covered by the READ_ONLY exemption below:
    # the clipboard routinely holds copied passwords/OTPs, and read_file
    # must not become a silent path to .env / settings / key files. Both
    # still run unattended only in full_access (handled above).
    if name == "get_clipboard":
        return True
    # Installing a skill downloads third-party instructions/scripts, and
    # running a skill script is command execution: both always ask,
    # except full_access (handled above).
    if name == "run_skill_script":
        return True
    if name == "manage_skills" and str((args or {}).get("action", "")).strip().lower() == "install":
        return True
    if name == "read_file" and is_sensitive_read_path((args or {}).get("path", "")):
        return True
    if name in READ_ONLY or (name == "browser_tabs" and args.get("action", "list") == "list"):
        return False
    _act = str((args or {}).get("action", "") or "").strip().lower()
    if name == "manage_skills" and _act in ("list", "get", "refresh"):
        return False
    if name == "manage_mcp_plugins" and _act in ("list", "templates"):
        return False
    if name == "self_update" and _act == "check":
        return False
    if name == "manage_persona_memory" and _act == "read":
        return False
    if level == "ask" or level not in VALID_LEVELS:
        return True
    if name in ROUTINE:
        return False
    if level == "full_auto":
        if name in FULL_AUTO_ALLOWED:
            return False
        if name in ("browser_open", "open_url"):
            u = str(args.get("url", "")).strip().lower()
            if u.startswith(("https://", "http://localhost", "http://127.0.0.1")):
                return False
        if name == "create_reminder_or_cron":
            return bool(args.get("autoExecute", False))
        if name == "write_file":
            return os.path.lexists(os.path.expanduser(str(args.get("path", ""))))
    return True


# Routine interaction tools the user may allow once for the whole session
# (balanced/full_auto only — the caller passes remember=True). A browser
# task otherwise prompts for every single click/drag/fill, which reads as
# an endless popup pile-up. Destructive and sensitive actions are never in
# this set and always prompt.
SESSION_REMEMBER_TOOLS = frozenset({
    "browser_click", "browser_drag", "browser_fill", "browser_press",
    "browser_scroll", "click_coordinates", "click_element",
    "click_screen_text", "drag_mouse",
})
# After a decline, an identical retry inside this window returns "declined"
# without a new popup (agent retry loops were re-prompting instantly).
DECLINE_COOLDOWN_SECONDS = 30


class ApprovalDialog:
    """One visible popup at a time, queued; identical concurrent requests
    share one popup and one answer; routine interaction tools can be
    allowed for the session. Previously every ask() spawned its own
    MessageBox immediately, so parallel/repeated actions stacked popups
    in the background faster than the user could answer them."""

    def __init__(self):
        self._lock = threading.Lock()
        self._pending = set()          # cancel signals of live asks
        self._show_lock = threading.Lock()  # serializes visible popups
        self._inflight = {}            # signature -> [done Event, result]
        self._session_allowed = set()  # tool names allowed this session
        self._declined_until = {}      # signature -> monotonic deadline

    def cancel(self):
        with self._lock:
            for signal in self._pending:
                signal.set()

    def ask(self, name, args, notify, timeout=60, remember=False):
        details = sanitize_args(name, args)
        preview = str(args.get("command", "")) if name == "run_powershell" else json.dumps(details, ensure_ascii=False)
        if len(preview) > 3000 or "\0" in preview:
            return "preview_unavailable"
        signature = name + "\n" + preview
        remember = bool(remember) and name in SESSION_REMEMBER_TOOLS \
            and not is_destructive(name, args)
        with self._lock:
            if remember and name in self._session_allowed:
                return "approved"
            if self._declined_until.get(signature, 0) > time.monotonic():
                return "declined"
            entry = self._inflight.get(signature)
            if entry is None:
                entry = [threading.Event(), None]
                self._inflight[signature] = entry
                owner = True
            else:
                owner = False
        if not owner:
            # Same action already has a popup up: share its answer instead
            # of stacking a second dialog for the identical request.
            entry[0].wait(timeout + 5)
            return entry[1] or "expired"
        signal = threading.Event()
        with self._lock:
            self._pending.add(signal)
        result = "dialog_unavailable"
        try:
            # Queue behind any popup already visible; bail out if cancelled
            # while waiting so a stopped task leaves no orphan dialog.
            while not self._show_lock.acquire(timeout=0.1):
                if signal.is_set():
                    result = "cancelled"
                    return result
            try:
                if signal.is_set():
                    result = "cancelled"
                    return result
                result = self._show_once(name, preview, notify, timeout, signal)
                return result
            finally:
                self._show_lock.release()
        finally:
            with self._lock:
                self._pending.discard(signal)
                self._inflight.pop(signature, None)
                if result == "approved" and remember:
                    self._session_allowed.add(name)
                elif result == "declined":
                    self._declined_until[signature] = \
                        time.monotonic() + DECLINE_COOLDOWN_SECONDS
                entry[1] = result
                entry[0].set()

    def _show_once(self, name, preview, notify, timeout, signal):
        try:
            notify(f"Waiting for Windows approval: {name} (up to {timeout}s)")
            with subprocess.Popen([sys.executable, str(Path(__file__).resolve())],
                                  stdin=subprocess.PIPE, creationflags=subprocess.CREATE_NO_WINDOW) as proc:
                try:
                    proc.stdin.write(json.dumps([name, preview]).encode("ascii"))
                    proc.stdin.close()
                    deadline = time.monotonic() + timeout
                    while not signal.is_set() and time.monotonic() < deadline:
                        code = proc.poll()
                        if code is not None:
                            return {0: "approved", 2: "declined"}.get(code, "dialog_unavailable")
                        signal.wait(0.1)
                    return "cancelled" if signal.is_set() else "expired"
                finally:
                    if proc.poll() is None:
                        proc.kill()
        except OSError:
            return "dialog_unavailable"


class ApprovalAudit:
    """Append-only JSONL audit of every approval decision: auto-allowed,
    approved, declined, expired, cancelled, dialog_unavailable,
    preview_unavailable. One file per day in the workspace logs folder
    (06_Logs_And_Cron/approval_YYYY-MM-DD.jsonl), mirroring the
    cron-history convention; falls back to ~/.rose_pc when the workspace
    cannot be resolved. Never raises: a broken audit must never block
    the action it records."""

    def __init__(self, path=None, root=None):
        self._explicit_path = str(path) if path else None
        self._root = root
        self._lock = threading.Lock()

    def _resolve_path(self):
        if self._explicit_path:
            return self._explicit_path
        try:
            import src.core.workspace_manager as wm
            logs_dir = wm.get_workspace_paths(self._root)["logs_dir"]
        except Exception:
            logs_dir = os.path.join(os.path.expanduser("~"), ".rose_pc")
        day = datetime.now().strftime("%Y-%m-%d")
        return os.path.join(logs_dir, f"approval_{day}.jsonl")

    def record(self, level, name, args, decision, reason=None):
        """Append one audit line. Returns the file path, or None if the
        audit could not be written (never raises)."""
        try:
            summary = sanitize_args(name, args)
            try:
                args_json = json.dumps(summary, ensure_ascii=False, default=str)
            except Exception:
                args_json = "{}"
            if len(args_json) > 2000:
                args_value = {"_truncated": args_json[:2000]}
            else:
                args_value = summary
            entry = {
                "ts": datetime.now().isoformat(timespec="seconds"),
                "level": level,
                "tool": name,
                "decision": decision,
                "args": args_value,
            }
            action = str((args or {}).get("action", "") or "").strip()
            if action:
                entry["action"] = action
            if reason:
                entry["reason"] = str(reason)[:500]
            path = self._resolve_path()
            with self._lock:
                parent = os.path.dirname(path)
                if parent:
                    os.makedirs(parent, exist_ok=True)
                with open(path, "a", encoding="utf-8") as f:
                    f.write(json.dumps(entry, ensure_ascii=False) + "\n")
            return path
        except Exception:
            return None


if __name__ == "__main__":
    tool, preview = json.load(sys.stdin)
    # MB_YESNO | MB_ICONWARNING | MB_DEFBUTTON2 (No is the safe default) |
    # MB_SETFOREGROUND | MB_TOPMOST — the popup must come to the front and
    # ask clearly, not lurk behind other windows.
    text = f"Rose wants to run: {tool}\n\n{preview}\n\nAllow this?"
    result = ctypes.windll.user32.MessageBoxW(
        None, text, f"Rose — Allow {tool}?",
        0x04 | 0x30 | 0x100 | 0x10000 | 0x40000)
    sys.exit(0 if result == 6 else 2)
