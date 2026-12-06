import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.automation.pc_controller import PcController
from src.memory.workspace_rag import WorkspaceRagIndex


class TestWorkspaceRag(unittest.TestCase):
    def test_index_incremental_search_prune_and_controller_tool(self):
        with tempfile.TemporaryDirectory() as tmp:
            proj = os.path.join(tmp, "proj")
            os.makedirs(proj, exist_ok=True)
            py_file = os.path.join(proj, "auth_helper.py")
            with open(py_file, "w", encoding="utf-8") as f:
                f.write("def refresh_oauth_token(user_id: str):\n    return f'token:{user_id}'\n")
            secret_file = os.path.join(proj, ".env")
            with open(secret_file, "w", encoding="utf-8") as f:
                f.write("SECRET_API_KEY=do_not_index_me\n")

            rag = WorkspaceRagIndex(db_path=os.path.join(tmp, "rag.db"), roots=[proj])
            res1 = rag.index_roots()
            self.assertTrue(res1["ok"])
            self.assertEqual(res1["indexedFiles"], 1)

            # Second pass skips unmodified files incrementally
            res2 = rag.index_roots()
            self.assertEqual(res2["indexedFiles"], 0)
            self.assertEqual(res2["skippedFiles"], 1)

            # .env is strictly excluded
            sec = rag.search("do_not_index_me")
            self.assertEqual(len(sec["hits"]), 0)

            # Query via PcController even at strictest approval level ('ask')
            ctrl = PcController(
                should_send_screenshots=lambda: False,
                send_video_frame=lambda _b: None,
                rag_index=rag,
                approval_level=lambda: "ask",
            )
            hit_res = ctrl.execute("search_workspace_rag", {"query": "refresh_oauth_token"})
            self.assertTrue(hit_res["ok"])
            self.assertGreaterEqual(len(hit_res["hits"]), 1)
            self.assertIn("auth_helper.py", hit_res["hits"][0]["relPath"])
            self.assertEqual(hit_res["hits"][0]["symbolHint"], "refresh_oauth_token")

            # Removing file prunes chunks on next index
            os.remove(py_file)
            res3 = rag.index_roots()
            self.assertEqual(res3["removedFiles"], 1)
            self.assertEqual(res3["totalFiles"], 0)


if __name__ == "__main__":
    unittest.main()
