import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.memory.cron_scheduler import PcCronScheduler
from src.automation.macro_recorder import MacroRecorder, coalesce_events
from src.memory.memory_store import MemoryVectorStore


class TestMacroRecorder(unittest.TestCase):
    def test_default_macros_dir_uses_workspace_files_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            with unittest.mock.patch.dict(os.environ, {"ROSE_WORKSPACE_ROOT": tmp}):
                rec = MacroRecorder()
                self.assertEqual(
                    os.path.normpath(rec.macros_dir),
                    os.path.normpath(os.path.join(tmp, "05_Tasks_And_Files", "Macros")),
                )

    def test_coalesce_events_merges_typing_and_redacts_password_windows(self):
        raw = [
            {"kind": "click", "x": 100, "y": 200, "button": "left", "ts": 1.0, "windowTitle": "Notepad"},
            {"kind": "char", "char": "h", "ts": 1.1, "windowTitle": "Notepad"},
            {"kind": "char", "char": "i", "ts": 1.2, "windowTitle": "Notepad"},
            {"kind": "char", "char": "s", "ts": 1.4, "windowTitle": "1Password Vault"},
            {"kind": "char", "char": "e", "ts": 1.5, "windowTitle": "1Password Vault"},
            {"kind": "hotkey", "keys": "ctrl+s", "ts": 1.8, "windowTitle": "Notepad"},
        ]
        steps = coalesce_events(raw)
        self.assertEqual(steps[0]["kind"], "click")
        self.assertEqual(steps[1]["kind"], "type_text")
        self.assertEqual(steps[1]["text"], "hi")
        self.assertEqual(steps[2]["kind"], "hotkey")
        self.assertEqual(steps[2]["keys"], "ctrl+s")
        # Ensure nothing from 1Password Vault survived
        self.assertFalse(any("se" in str(s) for s in steps))

    def test_save_replay_and_promote_to_cron(self):
        with tempfile.TemporaryDirectory() as tmp:
            ctrl = Mock()
            ctrl.execute.return_value = {"ok": True}
            rec = MacroRecorder(macros_dir=os.path.join(tmp, "Macros"), controller=ctrl)
            saved = rec.save_macro(
                name="Morning Routine",
                steps=[
                    {"kind": "open_url", "url": "https://example.com"},
                    {"kind": "click", "x": 400, "y": 300, "button": "left"},
                    {"kind": "type_text", "text": "hello"},
                    {"kind": "hotkey", "keys": "enter"},
                ],
            )
            self.assertEqual(saved["stepCount"], 4)

            rep = rec.replay_macro(saved["id"], fast=True)
            self.assertTrue(rep["ok"])
            self.assertEqual(rep["executed"], 4)
            self.assertEqual(ctrl.execute.call_count, 4)

            store = MemoryVectorStore(db_path=os.path.join(tmp, "mem.db"))
            promo = rec.promote_to_cron(saved["id"], store, schedule_type="daily", schedule_value="09:00")
            self.assertTrue(promo["ok"])
            jobs = store.list_cron_jobs()
            self.assertEqual(len(jobs), 1)
            self.assertEqual(jobs[0]["action_type"], "macro")
            self.assertEqual(jobs[0]["action_target"], saved["id"])


if __name__ == "__main__":
    unittest.main()
