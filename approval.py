import ctypes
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
get_clipboard get_system_status wait_seconds search_memory list_reminders research_brief web_search
fetch_webpage browser_snapshot browser_get_text browser_wait browser_list_profiles discover_pc_agents
inspect_user_intelligence list_projects_and_sessions vault_list_sites stop_voice_session""".split())
ROUTINE = set("""move_mouse scroll_screen focus_window control_volume media_control browser_scroll
save_memory set_user_profile toggle_reminder record_recommendation_outcome""".split())
FULL_AUTO_ALLOWED = set("""browser_click browser_fill browser_press browser_tabs browser_switch_profile
browser_close click_coordinates click_element click_screen_text drag_mouse type_text press_hotkey
open_app call_pc_agent resume_project_session manage_goal correct_user_model set_clipboard
delete_reminder""".split())


def needs_approval(level, name, args):
    if level == "full_access":
        return False
    if name in READ_ONLY or (name == "browser_tabs" and args.get("action", "list") == "list"):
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


class ApprovalDialog:
    def __init__(self):
        self._lock = threading.Lock()
        self._pending = set()

    def cancel(self):
        with self._lock:
            for signal in self._pending:
                signal.set()

    def ask(self, name, args, notify, timeout=60):
        details = {k: v for k, v in args.items() if k not in ("password", "token", "apiKey")}
        if name in ("browser_fill", "type_text", "set_clipboard", "write_file"):
            details = {k: v for k, v in details.items() if k not in ("text", "value", "content")}
        preview = str(args.get("command", "")) if name == "run_powershell" else json.dumps(details, ensure_ascii=False)
        if len(preview) > 3000 or "\0" in preview:
            return "preview_unavailable"
        signal = threading.Event()
        with self._lock:
            self._pending.add(signal)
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
        finally:
            with self._lock:
                self._pending.discard(signal)


if __name__ == "__main__":
    tool, preview = json.load(sys.stdin)
    result = ctypes.windll.user32.MessageBoxW(None, preview, f"Rose — Allow {tool}?",
                                             0x04 | 0x30 | 0x100 | 0x40000)
    sys.exit(0 if result == 6 else 2)
