import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from src.core.approval import ApprovalAudit, is_destructive, needs_approval
from src.automation.pc_controller import PcController


class ApprovalAuditTests(unittest.TestCase):
    def test_destructive_tools_require_approval_at_every_level(self):
        for tool in ("delete_memory", "delete_reminder", "delete_cron_job"):
            for level in ("ask", "balanced", "full_auto"):
                self.assertTrue(
                    needs_approval(level, tool, {"id": 1}),
                    f"{tool} must need approval at {level}",
                )
            # full_access means the user explicitly chose no popups at all.
            self.assertFalse(needs_approval("full_access", tool, {"id": 1}))

    def test_destructive_subactions_require_approval(self):
        # manage_goal / correct_user_model with action=delete used to be
        # auto-allowed in full_auto because the tool name was listed.
        for level in ("balanced", "full_auto"):
            self.assertTrue(needs_approval(level, "manage_goal", {"action": "delete", "goalId": 2}))
            self.assertTrue(needs_approval(level, "correct_user_model", {"action": "delete", "entryId": 3}))
        # Non-delete sub-actions keep their old behaviour: auto-allowed in
        # full_auto, approval needed at balanced (unchanged).
        for args in ({"action": "progress", "goalId": 2}, {"action": "upsert", "title": "x"}):
            self.assertFalse(needs_approval("full_auto", "manage_goal", args))
            self.assertTrue(needs_approval("balanced", "manage_goal", args))
        for args in ({"action": "list"}, {"action": "upsert", "key": "k"}):
            self.assertFalse(needs_approval("full_auto", "correct_user_model", args))
            self.assertTrue(needs_approval("balanced", "correct_user_model", args))
        self.assertFalse(needs_approval("full_access", "manage_goal", {"action": "delete"}))

    def test_is_destructive_edge_cases(self):
        self.assertTrue(is_destructive("delete_memory", None))  # tool name alone is enough
        self.assertTrue(is_destructive("delete_memory", {}))
        self.assertTrue(is_destructive("manage_goal", {"action": "DELETE "}))  # case/space-insensitive
        self.assertTrue(is_destructive("manage_goal", {"action": "DELETE"}))
        self.assertFalse(is_destructive("save_memory", {"action": "delete"}))
        self.assertFalse(is_destructive("click_screen_text", {}))

    def test_non_destructive_behaviour_unchanged(self):
        self.assertFalse(needs_approval("full_auto", "click_screen_text", {"query": "Join"}))
        self.assertFalse(needs_approval("balanced", "save_memory", {}))
        self.assertTrue(needs_approval("ask", "save_memory", {}))
        self.assertTrue(needs_approval("full_auto", "run_powershell", {"command": "echo hi"}))
        self.assertFalse(needs_approval("balanced", "search_memory", {}))

    def _read_entries(self, path):
        text = Path(path).read_text(encoding="utf-8")
        return [json.loads(line) for line in text.splitlines() if line.strip()]

    def test_audit_records_decisions_and_strips_secrets(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = str(Path(tmp, "audit.jsonl"))
            audit = ApprovalAudit(path=path)
            self.assertEqual(audit.record("balanced", "search_memory", {"query": "x"}, "auto_allowed"), path)
            audit.record("full_auto", "delete_memory", {"id": 7, "password": "s3cr3t"}, "declined")
            audit.record("ask", "run_powershell", {"command": "echo hi", "token": "abc"}, "approved")
            entries = self._read_entries(path)
            self.assertEqual(len(entries), 3)
            self.assertEqual(entries[0]["decision"], "auto_allowed")
            self.assertEqual(entries[0]["tool"], "search_memory")
            self.assertEqual(entries[1]["decision"], "declined")
            self.assertEqual(entries[1]["args"], {"id": 7})
            self.assertEqual(entries[2]["args"], {"command": "echo hi"})
            raw = Path(path).read_text(encoding="utf-8")
            self.assertNotIn("s3cr3t", raw)
            self.assertNotIn("abc", raw)
            for entry in entries:
                self.assertIn("ts", entry)
                self.assertIn("level", entry)

    def test_audit_truncates_huge_args(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = str(Path(tmp, "audit.jsonl"))
            ApprovalAudit(path=path).record("balanced", "write_file",
                                            {"path": "x.txt", "content": "y" * 5000}, "auto_allowed")
            entries = self._read_entries(path)
            self.assertEqual(len(entries), 1)
            # write_file content is stripped by sanitize_args, so the stored
            # args stay small; the truncation path is covered by a raw blob:
            ApprovalAudit(path=path).record("balanced", "get_system_status",
                                            {"blob": "z" * 5000}, "auto_allowed")
            entries = self._read_entries(path)
            self.assertIn("_truncated", entries[1]["args"])
            self.assertLess(len(json.dumps(entries[1]["args"])), 2500)

    def test_audit_never_raises_on_unwritable_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            blocker = Path(tmp, "blocker")
            blocker.write_text("not a dir")
            audit = ApprovalAudit(path=str(blocker / "audit.jsonl"))
            self.assertIsNone(audit.record("balanced", "search_memory", {}, "auto_allowed"))

    def test_audit_default_path_is_daily_workspace_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            audit = ApprovalAudit(root=tmp)
            path = audit.record("balanced", "search_memory", {}, "auto_allowed")
            self.assertTrue(path.startswith(tmp))
            self.assertIn("06_Logs_And_Cron", path)
            self.assertIn("approval_", os.path.basename(path))
            self.assertTrue(path.endswith(".jsonl"))

    def test_controller_execute_audits_both_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            audit_path = str(Path(tmp, "audit.jsonl"))
            ctrl = PcController(lambda: False, lambda _: None,
                                approval_level=lambda: "full_auto",
                                audit_log_path=audit_path)
            # Destructive call: dialog declines -> no execution, audited.
            with patch.object(ctrl.approval, "ask", return_value="declined"):
                result = ctrl.execute("delete_memory", {"id": 1})
            self.assertEqual(result["approval"], "declined")
            self.assertFalse(result["ok"])
            # Read-only call: auto-allowed, audited.
            ctrl.execute("search_memory", {"query": "x"})
            entries = self._read_entries(audit_path)
            self.assertEqual(len(entries), 2)
            self.assertEqual(entries[0]["decision"], "declined")
            self.assertEqual(entries[0]["tool"], "delete_memory")
            self.assertEqual(entries[1]["decision"], "auto_allowed")
            self.assertEqual(entries[1]["tool"], "search_memory")

    def test_controller_execute_audits_approved_delete(self):
        with tempfile.TemporaryDirectory() as tmp:
            audit_path = str(Path(tmp, "audit.jsonl"))
            ctrl = PcController(lambda: False, lambda _: None,
                                approval_level=lambda: "full_auto",
                                audit_log_path=audit_path)
            # delete_memory with an approved dialog proceeds to dispatch;
            # memory_store is None here, so the dispatch fails — but the
            # audit must still show the approval that let it run.
            with patch.object(ctrl.approval, "ask", return_value="approved"):
                ctrl.execute("delete_memory", {"id": 1})
            entries = self._read_entries(audit_path)
            self.assertEqual(len(entries), 1)
            self.assertEqual(entries[0]["decision"], "approved")
            self.assertEqual(entries[0]["tool"], "delete_memory")


if __name__ == "__main__":
    unittest.main()
