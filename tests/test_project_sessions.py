import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import src.automation.agent_caller as agent_caller
from src.intelligence import UserIntelligenceEngine
from src.memory.memory_store import MemoryVectorStore
from src.automation.pc_controller import PcController


class TestProjectAndSessionResume(unittest.TestCase):
    def test_project_history_and_resume_same_spot(self):
        with tempfile.TemporaryDirectory() as tmp:
            proj_dir = os.path.join(tmp, "my_cool_app")
            os.makedirs(proj_dir, exist_ok=True)
            store = MemoryVectorStore(os.path.join(tmp, "proj.db"))
            eng = UserIntelligenceEngine(store, start_worker=False)
            ctrl = PcController(lambda: False, lambda _: None, memory_store=store, intelligence_engine=eng)

            # 1. Run Claude Code on my_cool_app via call_pc_agent -> auto-records project, history, & session
            with patch.object(agent_caller, "_find_cli", side_effect=lambda n, *a: r"C:\fake\claude.ps1" if "claude" in n else None), patch.object(
                agent_caller, "_get_start_apps", return_value=[]
            ), patch.object(
                agent_caller,
                "_run_headless_cli",
                return_value={"ok": True, "exitCode": 0, "output": "Implemented login screen cleanly", "cwd": proj_dir},
            ):
                res = ctrl.execute(
                    "call_pc_agent",
                    {
                        "agent": "claude",
                        "taskType": "coding",
                        "prompt": "Build login screen",
                        "session": "sess-login-42",
                        "workingDir": proj_dir,
                    },
                )
            self.assertTrue(res["ok"], res)

            listed = ctrl.execute("list_projects_and_sessions", {"query": "my_cool_app", "includeExternal": False})
            self.assertTrue(listed["ok"])
            self.assertEqual(len(listed["projects"]), 1)
            proj = listed["projects"][0]
            self.assertEqual(proj["lastAgent"], "claude")
            self.assertEqual(proj["lastSessionId"], "sess-login-42")
            self.assertEqual(os.path.normpath(proj["rootPath"]), os.path.normpath(proj_dir))
            self.assertIn("Implemented login screen", proj["lastSummary"])
            self.assertEqual(len(proj["history"]), 1)

            # 2. Resume later with just project='latest' or 'my_cool_app' -> resumes exact agent, dir, & session!
            with patch.object(
                agent_caller,
                "call_pc_agent",
                return_value={"ok": True, "selectedAgent": "claude", "mode": "headless", "output": "Added validation"},
            ) as mock_call:
                resumed = ctrl.execute(
                    "resume_project_session",
                    {"project": "latest", "prompt": "Add form validation"},
                )
            self.assertTrue(resumed["ok"], resumed)
            self.assertEqual(resumed["resumedFrom"]["agent"], "claude")
            self.assertEqual(resumed["resumedFrom"]["session"], "sess-login-42")
            self.assertEqual(os.path.normpath(resumed["resumedFrom"]["workingDir"]), os.path.normpath(proj_dir))
            mock_call.assert_called_once()
            kwargs = mock_call.call_args.kwargs
            self.assertEqual(kwargs["agent"], "claude")
            self.assertEqual(kwargs["session"], "sess-login-42")
            self.assertEqual(os.path.normpath(kwargs["working_dir"]), os.path.normpath(proj_dir))

            # History grew to 2 entries preserving full timeline
            after = ctrl.execute("list_projects_and_sessions", {"query": "my_cool_app", "includeExternal": False})
            self.assertEqual(len(after["projects"][0]["history"]), 2)
            self.assertEqual(after["projects"][0]["openCount"], 2)


if __name__ == "__main__":
    unittest.main()
