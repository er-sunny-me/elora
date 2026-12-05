import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app import RosePcBackend, public_settings
from desktop_provider import DesktopProvider
from pc_controller import PcController
from gemini_live import PcSettings
from memory_store import MemoryVectorStore
from research_helper import research_brief


class AgentWorkflows(unittest.TestCase):
    def test_saved_keys_stay_out_of_ui(self):
        cfg = PcSettings(api_key="sample-g", inception_api_key="sample-i", tavily_api_key="sample-t")
        self.assertNotIn("sample-", str(public_settings(cfg)))

    def test_reminder_only_records_result_without_launching(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = MemoryVectorStore(os.path.join(tmp, "db"))
            job = store.create_cron_job("Open", "Open", "once", "1m", False, "open_app", "Demo")
            backend = Mock(memory_store=store)
            RosePcBackend._on_cron_triggered(backend, store.list_cron_jobs()[0])
            backend.controller.execute.assert_not_called()
            backend.live_client.send_text_prompt_threadsafe.assert_not_called()
            self.assertEqual(store.list_cron_jobs()[0]["lastOutcome"], "Reminder triggered")
            self.assertTrue(store.delete_cron_job(job["id"]))

    def test_mercury_stop_discards_queued_work(self):
        with tempfile.TemporaryDirectory() as tmp, patch("app.MemoryVectorStore", return_value=MemoryVectorStore(os.path.join(tmp, "db"))), patch.object(RosePcBackend, "_load_settings", return_value=PcSettings(inception_api_key="test")), patch.object(RosePcBackend, "_refresh_env_settings"):
            backend = RosePcBackend()
            entered, release = threading.Event(), threading.Event()
            def task(**kwargs):
                entered.set()
                release.wait(3)
                return "done"
            backend.inception_client.run_task = Mock(side_effect=task)
            self.assertTrue(backend.send_text("first")["ok"])
            self.assertTrue(entered.wait(2))
            self.assertEqual(backend.send_text("second")["queued"], 1)
            third = backend.send_text("third")
            self.assertTrue(backend.cancel_queued_task(third["id"])["ok"])
            self.assertFalse(backend.cancel_queued_task(third["id"])["ok"])
            self.assertTrue(backend.stop_session()["stopping"])
            release.set()
            deadline = time.monotonic() + 3
            while backend.state != "idle" and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertEqual(backend.state, "idle")
            self.assertEqual(backend.inception_client.run_task.call_count, 1)
            self.assertEqual(backend._text_history, [])
            self.assertEqual([t["state"] for t in backend.memory_store.list_tasks()], ["cancelled"] * 3)

    def test_task_history_preserves_evidence_and_marks_interruption(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "db")
            store = MemoryVectorStore(path)
            first = store.create_task("Write a test note")
            store.add_task_step(first, "write_file", "verified")
            store.update_task(first, "answered", "Saved")
            second = store.create_task("Waiting task")
            reopened = MemoryVectorStore(path)
            reopened.interrupt_unfinished_tasks()
            latest, earlier = reopened.list_tasks()
            self.assertEqual((latest["id"], latest["state"]), (second, "interrupted"))
            self.assertEqual(earlier["steps"], [{"tool": "write_file", "outcome": "verified"}])
            active = reopened.create_task("Keep this")
            reopened.clear_finished_tasks()
            self.assertEqual([r["id"] for r in reopened.list_tasks()], [active])

    def test_brief_deduplicates_sources_and_reports_missing_evidence(self):
        def search(q, **kwargs):
            return {"results": [] if q == "missing" else [{"url": "https://example.com/a#" + q}]}
        with patch("research_helper.web_search", side_effect=search):
            result = research_brief(["a", "b", "missing"])
        self.assertTrue(result["partial"])
        self.assertEqual([x["sourceIds"] for x in result["findings"]], [[1], [1], []])

    def test_context_excludes_unrelated_local_memory(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = MemoryVectorStore(os.path.join(tmp, "db"))
            store.save_memory("espresso grinder")
            store.save_memory("violet wallpaper")
            context = store.build_context_snapshot("espresso")
            self.assertIn("espresso grinder", context)
            self.assertNotIn("violet wallpaper", context)

    @unittest.skipUnless(DesktopProvider().executable.is_file(), "optional Windows provider")
    def test_desktop_reference_changes_owned_fixture(self):
        # Only inspect our test window. Put it outside the work area.
        script = """
Add-Type -AssemblyName System.Windows.Forms
$form = New-Object Windows.Forms.Form
$form.Text = 'Rose provider fixture'
$form.ShowInTaskbar = $false
$form.StartPosition = 'Manual'
$form.Location = New-Object Drawing.Point(-8000,-8000)
$button = New-Object Windows.Forms.Button
$button.Text = 'Before'
$button.Add_Click({ $button.Text = 'After' })
$form.Controls.Add($button)
$form.Add_Shown({ [Console]::WriteLine($form.Handle.ToInt64()); [Console]::Out.Flush() })
[Windows.Forms.Application]::Run($form)
"""
        with subprocess.Popen(["powershell", "-NoProfile", "-STA", "-Command", script],
                              stdout=subprocess.PIPE, text=True, creationflags=subprocess.CREATE_NO_WINDOW) as proc:
            try:
                hwnd = int(proc.stdout.readline())
                ctrl = PcController(lambda: False, lambda _: None)
                with patch("pc_controller.user32.GetForegroundWindow", return_value=hwnd), patch.object(ctrl, "list_open_windows", return_value=[]):
                    state = ctrl.execute("get_screen_state", {"includeScreenshot": False})
                    self.assertEqual(state["provider"], "agent-desktop")
                    ref = next(item["id"] for item in state["elements"] if item["name"] == "Before")
                    result = ctrl.execute("click_element", {"elementId": ref, "expectedControlName": "After"})
                    self.assertTrue(result["verified"], result)
            finally:
                proc.terminate()

    def test_cron_toggle_and_hotkey_owner_selection(self):
        with tempfile.TemporaryDirectory() as tmp, patch("app.MemoryVectorStore", return_value=MemoryVectorStore(os.path.join(tmp, "db"))), patch.object(RosePcBackend, "_load_settings", return_value=PcSettings(api_key="test-key")), patch.object(RosePcBackend, "_refresh_env_settings"):
            backend = RosePcBackend()
            job = backend.memory_store.create_cron_job("Mute", "Mute", "once", "5m", True, "control_volume", "mute")
            self.assertTrue(backend.memory_store.toggle_cron_job(job["id"], False))
            self.assertEqual(backend.memory_store.list_cron_jobs()[0]["enabled"], 0)
            self.assertTrue(backend.memory_store.toggle_cron_job(job["id"], True))
            self.assertEqual(backend.memory_store.list_cron_jobs()[0]["enabled"], 1)

            backend.controller.execute = Mock(return_value={"ok": True})
            RosePcBackend._on_cron_triggered(backend, backend.memory_store.list_cron_jobs()[0])
            backend.controller.execute.assert_called_with("control_volume", {"action": "mute"})

            ws1, ws2 = Mock(id="tab-1"), Mock(id="tab-2")
            backend._ws_clients.update([ws1, ws2])
            with patch.object(backend.live_client, "run_session", return_value=None), patch("app.asyncio.run"):
                res = backend.start_session(None)
                self.assertTrue(res["ok"])
                self.assertIn(backend._audio_owner, (ws1, ws2))
                if backend._session_thread:
                    backend._session_thread.join(timeout=2)
                backend.stop_session()
