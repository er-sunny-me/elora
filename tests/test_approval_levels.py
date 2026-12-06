import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from src.core.approval import ApprovalDialog, LEVELS, needs_approval
from src.app import RosePcBackend
from src.voice.gemini_live import PcSettings
from src.automation.pc_controller import PcController


class ApprovalLevels(unittest.TestCase):
    def test_profiles_and_legacy_settings(self):
        for level in LEVELS:
            settings = PcSettings.from_dict({"approval_level": level})
            self.assertEqual(PcSettings.from_dict(settings.to_dict()).approval_level, level)
            self.assertTrue(needs_approval(level, "run_powershell", {}))
            self.assertFalse(needs_approval(level, "search_memory", {}))
        self.assertTrue(needs_approval("ask", "save_memory", {}))
        self.assertFalse(needs_approval("balanced", "save_memory", {}))
        self.assertTrue(needs_approval("balanced", "open_app", {"app": "notepad"}))
        self.assertFalse(needs_approval("full_auto", "open_app", {"app": "notepad"}))
        self.assertEqual(PcSettings.from_dict({"confirm_sensitive": False}).approval_level, "full_auto")
        self.assertEqual(PcSettings.from_dict({"approval_level": "typo"}).approval_level, "balanced")

    def test_expired_approval_does_not_overwrite(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp, "note.txt")
            path.write_text("original")
            ctrl = PcController(lambda: False, lambda _: None, approval_level=lambda: "full_auto")
            with patch.object(ctrl.approval, "ask", return_value="expired"):
                result = ctrl.execute("write_file", {"path": str(path), "content": "replacement"})
            self.assertEqual(result["approval"], "expired")
            self.assertEqual(path.read_text(), "original")

    def test_waiting_helper_expires_or_stops(self):
        launch = subprocess.Popen
        for cancel in (False, True):
            gate = ApprovalDialog()
            started = threading.Event()
            def helper(*args, **kwargs):
                child = launch([sys.executable, "-c", "import sys,time;sys.stdin.read();time.sleep(10)"], **kwargs)
                started.set()
                return child
            results = []
            with patch("src.core.approval.subprocess.Popen", side_effect=helper):
                worker = threading.Thread(target=lambda: results.append(gate.ask("fixture", {}, lambda _: None, timeout=5 if cancel else 0.1)))
                worker.start()
                self.assertTrue(started.wait(2))
                if cancel:
                    gate.cancel()
                worker.join(2)
                self.assertEqual(results, ["cancelled" if cancel else "expired"])

    def test_voice_halts_after_repeated_failures_until_user_speaks(self):
        # Exercise the actual callbacks without opening a live session.
        backend = RosePcBackend.__new__(RosePcBackend)
        for name in ("live_client", "controller", "intelligence", "_set_state", "_append_log",
                     "_reset_stream_logs", "_upsert_stream_log"):
            setattr(backend, name, Mock())
        backend._audio_owner = object()
        backend._new_voice_request()
        backend._wire_client()
        backend.controller.execute.side_effect = lambda *args: {"ok": False, "exitCode": 1}
        call = backend.live_client.on_tool_call
        call("run_powershell", {})
        self.assertTrue(call("run_powershell", {})["blocked"])
        self.assertTrue(call("type_text", {})["blocked"])
        self.assertEqual(backend.controller.execute.call_count, 2)
        backend.live_client.on_input_transcript("new task", True)
        call("get_system_status", {})
        self.assertEqual(backend.controller.execute.call_count, 3)

    def test_full_access_no_popups_and_agent_logs_on_disk(self):
        import src.core.workspace_manager as wm

        self.assertEqual(PcSettings.from_dict({"approval_level": "full_access"}).approval_level, "full_access")
        for tool in ("run_powershell", "write_file", "open_app", "call_pc_agent", "vault_blind_autofill", "browser_click"):
            self.assertFalse(needs_approval("full_access", tool, {"command": "echo hi", "path": "x"}))
        # full_auto allows routine clicks, typing, agent calls, and apps without popups
        self.assertFalse(needs_approval("full_auto", "click_screen_text", {"query": "Join"}))
        self.assertFalse(needs_approval("full_auto", "call_pc_agent", {"agent": "hermes"}))
        self.assertFalse(needs_approval("full_auto", "open_app", {"app": "Discord"}))

        with tempfile.TemporaryDirectory() as td:
            log_file = wm.append_agent_log_file("Rose", "Completed autonomous task", kind="chat", root=td)
            cron_file = wm.append_cron_history_file({"jobId": 1, "title": "Check", "outcome": "OK"}, root=td)
            self.assertTrue(os.path.isfile(log_file))
            self.assertTrue(os.path.isfile(cron_file))
            self.assertIn("Completed autonomous task", Path(log_file).read_text(encoding="utf-8"))
            self.assertIn("Check", Path(cron_file).read_text(encoding="utf-8"))
