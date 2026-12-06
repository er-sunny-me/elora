import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import src.automation.agent_caller as agent_caller
from src.memory.memory_store import MemoryVectorStore
from src.automation.pc_controller import PcController
import src.core.workspace_manager as wm


class TestDesktopWorkspace(unittest.TestCase):
    def test_first_run_creates_tree_and_saves_everything_inside_workspace(self):
        with tempfile.TemporaryDirectory() as tmp_desktop:
            ws_root = os.path.join(tmp_desktop, wm.WORKSPACE_FOLDER_NAME)
            with patch.dict(os.environ, {"ROSE_DESKTOP_DIR": tmp_desktop, "ROSE_WORKSPACE_ROOT": ""}):
                first = wm.initialize_desktop_workspace(migrate_legacy=False)
                self.assertTrue(first["firstRunCreated"])
                self.assertEqual(first["root"], ws_root)
                self.assertTrue(os.path.isfile(os.path.join(ws_root, "README.md")))
                for rel in wm.SUBFOLDERS:
                    self.assertTrue(os.path.isdir(os.path.join(ws_root, rel)), f"Missing {rel}")

                # Second run is idempotent and does not overwrite custom README edits
                with open(os.path.join(ws_root, "README.md"), "a", encoding="utf-8") as f:
                    f.write("\nCustom user note\n")
                second = wm.initialize_desktop_workspace(migrate_legacy=False)
                self.assertFalse(second["firstRunCreated"])
                with open(os.path.join(ws_root, "README.md"), "r", encoding="utf-8") as f:
                    self.assertIn("Custom user note", f.read())

                # DB initializes directly inside 02_Database/rose_memory.db
                store = MemoryVectorStore()
                self.assertEqual(store.db_path, os.path.join(ws_root, "02_Database", "rose_memory.db"))
                store.save_memory("Workspace memory preserved", use_api_embedding=False)

                # Relative write_file & read_file go into 05_Tasks_And_Files/Generated_Files
                ctrl = PcController(lambda: False, lambda _: None, memory_store=store)
                wres = ctrl.execute("write_file", {"path": "hello_note.txt", "content": "Rose saved here"})
                self.assertTrue(wres["ok"])
                expected_file = os.path.join(ws_root, "05_Tasks_And_Files", "Generated_Files", "hello_note.txt")
                self.assertEqual(os.path.abspath(wres["path"]), os.path.abspath(expected_file))
                self.assertTrue(os.path.isfile(expected_file))

                rres = ctrl.execute("read_file", {"path": "hello_note.txt"})
                self.assertTrue(rres["ok"])
                self.assertEqual(rres["content"], "Rose saved here")

                # Hermes research report auto-saves inside 04_Research_And_Writing/Hermes_Reports
                with patch.object(agent_caller, "_find_cli", return_value=r"C:\fake\hermes.exe"), patch.object(
                    agent_caller, "_get_start_apps", return_value=[]
                ), patch.object(
                    agent_caller,
                    "_run_headless_cli",
                    return_value={"ok": True, "exitCode": 0, "output": "Detailed Hermes research output"},
                ):
                    hres = ctrl.execute(
                        "call_pc_agent",
                        {"agent": "hermes", "taskType": "research", "prompt": "AI Desktop Architecture"},
                    )
                self.assertTrue(hres["ok"], hres)
                self.assertTrue(os.path.isfile(hres["savedReportPath"]))
                self.assertIn(os.path.join("04_Research_And_Writing", "Hermes_Reports"), hres["savedReportPath"])

                # Snapshot export writes cleanly inside 03_User_Intelligence/Exports
                exp_path = wm.export_full_intelligence_file({"test": True})
                self.assertTrue(os.path.isfile(exp_path))
                self.assertIn(os.path.join("03_User_Intelligence", "Exports"), exp_path)


if __name__ == "__main__":
    unittest.main()
