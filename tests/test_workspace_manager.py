"""Dedicated tests for workspace_manager.py (roadmap #8).

Covers the functions test_desktop_workspace.py only touches in passing:
save_hermes_report, save_intelligence_snapshot_files,
export_full_intelligence_file, append_agent_log_file,
append_cron_history_file, and the legacy ~/.rose_pc / ~/.gema_pc migration.
All offline; every test uses a TemporaryDirectory as the workspace root.
"""
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import src.core.workspace_manager as wm


class TestHermesReport(unittest.TestCase):
    def test_empty_output_returns_none_and_writes_nothing(self):
        with tempfile.TemporaryDirectory() as td:
            self.assertIsNone(wm.save_hermes_report("Topic", "", root=td))
            self.assertIsNone(wm.save_hermes_report("Topic", "   \n ", root=td))
            self.assertIsNone(wm.save_hermes_report("Topic", None, root=td))
            self.assertEqual(list(Path(td).rglob("*.md")), [])

    def test_none_topic_does_not_crash(self):
        # Old code built the header from topic_or_prompt.strip() while the
        # slug used the "report" fallback, so None crashed with AttributeError.
        with tempfile.TemporaryDirectory() as td:
            fpath = wm.save_hermes_report(None, "Some output", root=td)
            self.assertTrue(os.path.isfile(fpath))
            self.assertIn("Hermes Report", Path(fpath).read_text(encoding="utf-8"))

    def test_non_string_output_is_coerced_not_crashed(self):
        with tempfile.TemporaryDirectory() as td:
            fpath = wm.save_hermes_report("Topic", 12345, root=td)
            self.assertTrue(os.path.isfile(fpath))
            self.assertIn("12345", Path(fpath).read_text(encoding="utf-8"))

    def test_slug_sanitised_and_capped(self):
        with tempfile.TemporaryDirectory() as td:
            fpath = wm.save_hermes_report("A/B: test? report! " + "x" * 100, "body", root=td)
            name = os.path.basename(fpath)
            self.assertNotIn("/", name)
            self.assertNotIn(":", name)
            # stamp (15) + "_" + slug (<=48) + ".md"
            self.assertLessEqual(len(name), 15 + 1 + 48 + 3)

    def test_punctuation_only_topic_falls_back_to_report_slug(self):
        with tempfile.TemporaryDirectory() as td:
            fpath = wm.save_hermes_report("!!! ???", "body", root=td)
            self.assertIn("_report.md", os.path.basename(fpath))

    def test_same_second_save_does_not_overwrite(self):
        # Both saves land in the same second: the second report must get a
        # -2 suffix instead of silently overwriting the first.
        with tempfile.TemporaryDirectory() as td:
            first = wm.save_hermes_report("Same Topic", "first report body", root=td)
            second = wm.save_hermes_report("Same Topic", "second report body", root=td)
            self.assertNotEqual(first, second)
            self.assertTrue(os.path.isfile(first))
            self.assertTrue(os.path.isfile(second))
            self.assertIn("first report body", Path(first).read_text(encoding="utf-8"))
            self.assertIn("second report body", Path(second).read_text(encoding="utf-8"))
            self.assertIn("-2.md", os.path.basename(second))

    def test_unique_path_helper(self):
        with tempfile.TemporaryDirectory() as td:
            base = os.path.join(td, "file.md")
            self.assertEqual(wm._unique_path(base), base)
            Path(base).write_text("one", encoding="utf-8")
            self.assertEqual(wm._unique_path(base), os.path.join(td, "file-2.md"))
            Path(os.path.join(td, "file-2.md")).write_text("two", encoding="utf-8")
            self.assertEqual(wm._unique_path(base), os.path.join(td, "file-3.md"))


class TestIntelligenceSnapshots(unittest.TestCase):
    def test_empty_overview_writes_all_five_files_with_defaults(self):
        with tempfile.TemporaryDirectory() as td:
            out = wm.save_intelligence_snapshot_files({}, root=td)
            self.assertEqual(set(out), {"userModel", "goals", "projects", "knowledgeGraph", "temporal"})
            for key, fpath in out.items():
                self.assertTrue(os.path.isfile(fpath), key)
            self.assertEqual(json.loads(Path(out["userModel"]).read_text(encoding="utf-8")), {})
            self.assertEqual(json.loads(Path(out["goals"]).read_text(encoding="utf-8")), [])
            proj = json.loads(Path(out["projects"]).read_text(encoding="utf-8"))
            self.assertEqual(proj, {"projects": [], "codingSessions": []})
            temp = json.loads(Path(out["temporal"]).read_text(encoding="utf-8"))
            self.assertEqual(temp, {"temporal": {}, "behaviourChanges": []})

    def test_values_land_in_the_right_files(self):
        overview = {
            "userModel": {"name": "X"},
            "goals": [{"title": "ship"}],
            "projects": [{"name": "elora"}],
            "codingSessions": [{"id": 1}],
            "knowledgeGraph": {"nodes": 3},
            "temporal": {"morning": True},
            "behaviourChanges": ["late nights"],
        }
        with tempfile.TemporaryDirectory() as td:
            out = wm.save_intelligence_snapshot_files(overview, root=td)
            self.assertEqual(json.loads(Path(out["userModel"]).read_text(encoding="utf-8")), {"name": "X"})
            self.assertEqual(json.loads(Path(out["goals"]).read_text(encoding="utf-8")), [{"title": "ship"}])
            proj = json.loads(Path(out["projects"]).read_text(encoding="utf-8"))
            self.assertEqual(proj["projects"], [{"name": "elora"}])
            self.assertEqual(proj["codingSessions"], [{"id": 1}])
            self.assertEqual(json.loads(Path(out["temporal"]).read_text(encoding="utf-8"))["behaviourChanges"],
                         ["late nights"])

    def test_non_serialisable_value_does_not_drop_the_snapshot(self):
        # A datetime sneaking into the overview used to raise inside json.dump
        # and (via the caller's try/except) silently skip all five files.
        overview = {"userModel": {"lastSeen": datetime(2026, 12, 6, 1, 0, 0)}, "goals": []}
        with tempfile.TemporaryDirectory() as td:
            out = wm.save_intelligence_snapshot_files(overview, root=td)
            for fpath in out.values():
                self.assertTrue(os.path.isfile(fpath))
            um = json.loads(Path(out["userModel"]).read_text(encoding="utf-8"))
            self.assertEqual(um["lastSeen"], "2026-12-06 01:00:00")


class TestExportFile(unittest.TestCase):
    def test_same_second_exports_do_not_overwrite(self):
        with tempfile.TemporaryDirectory() as td:
            first = wm.export_full_intelligence_file({"n": 1}, root=td)
            second = wm.export_full_intelligence_file({"n": 2}, root=td)
            self.assertNotEqual(first, second)
            self.assertEqual(json.loads(Path(first).read_text(encoding="utf-8")), {"n": 1})
            self.assertEqual(json.loads(Path(second).read_text(encoding="utf-8")), {"n": 2})

    def test_non_serialisable_payload_still_exports(self):
        with tempfile.TemporaryDirectory() as td:
            fpath = wm.export_full_intelligence_file({"when": datetime(2026, 12, 6)}, root=td)
            self.assertEqual(json.loads(Path(fpath).read_text(encoding="utf-8"))["when"], "2026-12-06 00:00:00")


class TestAgentLogFile(unittest.TestCase):
    def test_empty_text_returns_none(self):
        with tempfile.TemporaryDirectory() as td:
            self.assertIsNone(wm.append_agent_log_file("Rose", "", root=td))
            self.assertIsNone(wm.append_agent_log_file("Rose", None, root=td))
            self.assertIsNone(wm.append_agent_log_file("Rose", "  \n ", root=td))

    def test_newlines_flattened_and_kind_uppercased(self):
        with tempfile.TemporaryDirectory() as td:
            fpath = wm.append_agent_log_file("Rose", "line one\nline two\rline three",
                                             kind="system", ts_label="01:02:03", root=td)
            lines = Path(fpath).read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(lines), 1)
            self.assertIn("[SYSTEM] Rose: line one line two line three", lines[0])
            self.assertTrue(lines[0].startswith("["))
            self.assertIn("01:02:03", lines[0])

    def test_none_kind_defaults_to_chat_and_line_is_kept(self):
        # Old code called kind.upper() unguarded: a None kind raised inside
        # the try/except and the log line was silently dropped.
        with tempfile.TemporaryDirectory() as td:
            fpath = wm.append_agent_log_file("Rose", "kept line", kind=None, root=td)
            self.assertIsNotNone(fpath)
            self.assertIn("[CHAT] Rose: kept line", Path(fpath).read_text(encoding="utf-8"))

    def test_two_appends_same_day_share_one_file(self):
        with tempfile.TemporaryDirectory() as td:
            first = wm.append_agent_log_file("Rose", "one", root=td)
            second = wm.append_agent_log_file("User", "two", root=td)
            self.assertEqual(first, second)
            text = Path(first).read_text(encoding="utf-8")
            self.assertIn("Rose: one", text)
            self.assertIn("User: two", text)

    def test_unwritable_root_returns_none_without_raising(self):
        with tempfile.TemporaryDirectory() as td:
            blocker = os.path.join(td, "not-a-dir")
            Path(blocker).write_text("x", encoding="utf-8")
            self.assertIsNone(wm.append_agent_log_file("Rose", "hi", root=blocker))


class TestCronHistoryFile(unittest.TestCase):
    def test_record_appended_as_one_json_line(self):
        with tempfile.TemporaryDirectory() as td:
            fpath = wm.append_cron_history_file({"jobId": 7, "title": "Check", "outcome": "OK"}, root=td)
            lines = Path(fpath).read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(lines), 1)
            rec = json.loads(lines[0])
            self.assertEqual(rec["jobId"], 7)
            self.assertEqual(rec["title"], "Check")
            self.assertIn("ts", rec)

    def test_second_record_appends_not_overwrites(self):
        with tempfile.TemporaryDirectory() as td:
            wm.append_cron_history_file({"jobId": 1}, root=td)
            fpath = wm.append_cron_history_file({"jobId": 2}, root=td)
            lines = Path(fpath).read_text(encoding="utf-8").splitlines()
            self.assertEqual([json.loads(l)["jobId"] for l in lines], [1, 2])

    def test_non_serialisable_value_kept_as_string(self):
        # Old code: json.dumps raised, the except swallowed it, the cron run
        # vanished from history with no trace.
        with tempfile.TemporaryDirectory() as td:
            fpath = wm.append_cron_history_file({"jobId": 3, "ranAt": datetime(2026, 12, 6, 1, 5)}, root=td)
            self.assertIsNotNone(fpath)
            rec = json.loads(Path(fpath).read_text(encoding="utf-8").splitlines()[0])
            self.assertEqual(rec["ranAt"], "2026-12-06 01:05:00")

    def test_none_record_writes_ts_only_line(self):
        with tempfile.TemporaryDirectory() as td:
            fpath = wm.append_cron_history_file(None, root=td)
            self.assertIsNotNone(fpath)
            rec = json.loads(Path(fpath).read_text(encoding="utf-8").splitlines()[0])
            self.assertIn("ts", rec)

    def test_unwritable_root_returns_none_without_raising(self):
        with tempfile.TemporaryDirectory() as td:
            blocker = os.path.join(td, "not-a-dir")
            Path(blocker).write_text("x", encoding="utf-8")
            self.assertIsNone(wm.append_cron_history_file({"jobId": 1}, root=blocker))


class TestWorkspacePathsAndInit(unittest.TestCase):
    def test_env_override_roots_everything(self):
        with tempfile.TemporaryDirectory() as td:
            with patch.dict(os.environ, {"ROSE_WORKSPACE_ROOT": td}):
                paths = wm.get_workspace_paths()
                self.assertEqual(paths["root"], os.path.abspath(td))
                self.assertEqual(paths["settings_path"],
                                 os.path.join(os.path.abspath(td), "01_Config", "settings.json"))

    def test_init_creates_tree_and_readme(self):
        with tempfile.TemporaryDirectory() as td:
            root = os.path.join(td, "ws")
            with patch.dict(os.environ, {"ROSE_WORKSPACE_ROOT": ""}):
                res = wm.initialize_desktop_workspace(root=root, migrate_legacy=False)
            self.assertTrue(res["ok"])
            self.assertTrue(res["firstRunCreated"])
            self.assertTrue(os.path.isfile(os.path.join(root, "README.md")))
            for rel in wm.SUBFOLDERS:
                self.assertTrue(os.path.isdir(os.path.join(root, rel)), rel)


class TestLegacyMigration(unittest.TestCase):
    def _make_legacy_db(self, path):
        conn = sqlite3.connect(path)
        try:
            conn.execute("CREATE TABLE memories (id INTEGER PRIMARY KEY, text TEXT)")
            conn.execute("INSERT INTO memories (text) VALUES (?)", ("legacy memory",))
            conn.commit()
        finally:
            conn.close()

    def test_migrates_settings_and_db_from_rose_pc(self):
        with tempfile.TemporaryDirectory() as td:
            legacy = os.path.join(td, ".rose_pc")
            os.makedirs(legacy)
            Path(os.path.join(legacy, "settings.json")).write_text('{"voice": "x"}', encoding="utf-8")
            self._make_legacy_db(os.path.join(legacy, "rose_memory.db"))
            root = os.path.join(td, "ws")
            with patch.dict(os.environ, {"ROSE_WORKSPACE_ROOT": ""}), \
                    patch.object(wm, "LEGACY_ROSE_DIR", legacy), \
                    patch.object(wm, "LEGACY_GEMA_DIR", os.path.join(td, ".gema_pc")):
                res = wm.initialize_desktop_workspace(root=root, migrate_legacy=True)
            self.assertIn("settings.json", res["migrated"])
            self.assertIn("rose_memory.db", res["migrated"])
            self.assertEqual(Path(os.path.join(root, "01_Config", "settings.json")).read_text(encoding="utf-8"),
                             '{"voice": "x"}')
            conn = sqlite3.connect(os.path.join(root, "02_Database", "rose_memory.db"))
            try:
                rows = conn.execute("SELECT text FROM memories").fetchall()
            finally:
                conn.close()
            self.assertEqual(rows, [("legacy memory",)])

    def test_migration_does_not_overwrite_existing_settings_or_db(self):
        with tempfile.TemporaryDirectory() as td:
            legacy = os.path.join(td, ".rose_pc")
            os.makedirs(legacy)
            Path(os.path.join(legacy, "settings.json")).write_text('{"voice": "old"}', encoding="utf-8")
            self._make_legacy_db(os.path.join(legacy, "rose_memory.db"))
            root = os.path.join(td, "ws")
            os.makedirs(os.path.join(root, "01_Config"))
            Path(os.path.join(root, "01_Config", "settings.json")).write_text('{"voice": "new"}', encoding="utf-8")
            os.makedirs(os.path.join(root, "02_Database"))
            self._make_legacy_db(os.path.join(root, "02_Database", "rose_memory.db"))
            with patch.dict(os.environ, {"ROSE_WORKSPACE_ROOT": ""}), \
                    patch.object(wm, "LEGACY_ROSE_DIR", legacy), \
                    patch.object(wm, "LEGACY_GEMA_DIR", os.path.join(td, ".gema_pc")):
                res = wm.initialize_desktop_workspace(root=root, migrate_legacy=True)
            self.assertEqual(res["migrated"], [])
            self.assertEqual(Path(os.path.join(root, "01_Config", "settings.json")).read_text(encoding="utf-8"),
                             '{"voice": "new"}')

    def test_falls_back_to_gema_pc_when_rose_pc_empty(self):
        with tempfile.TemporaryDirectory() as td:
            gema = os.path.join(td, ".gema_pc")
            os.makedirs(gema)
            Path(os.path.join(gema, "settings.json")).write_text('{"voice": "gema"}', encoding="utf-8")
            root = os.path.join(td, "ws")
            with patch.dict(os.environ, {"ROSE_WORKSPACE_ROOT": ""}), \
                    patch.object(wm, "LEGACY_ROSE_DIR", os.path.join(td, ".rose_pc")), \
                    patch.object(wm, "LEGACY_GEMA_DIR", gema):
                res = wm.initialize_desktop_workspace(root=root, migrate_legacy=True)
            self.assertIn("settings.json", res["migrated"])
            self.assertEqual(Path(os.path.join(root, "01_Config", "settings.json")).read_text(encoding="utf-8"),
                             '{"voice": "gema"}')

    def test_migration_skipped_when_workspace_root_env_set(self):
        with tempfile.TemporaryDirectory() as td:
            legacy = os.path.join(td, ".rose_pc")
            os.makedirs(legacy)
            Path(os.path.join(legacy, "settings.json")).write_text('{"voice": "old"}', encoding="utf-8")
            root = os.path.join(td, "ws")
            with patch.dict(os.environ, {"ROSE_WORKSPACE_ROOT": root}), \
                    patch.object(wm, "LEGACY_ROSE_DIR", legacy), \
                    patch.object(wm, "LEGACY_GEMA_DIR", os.path.join(td, ".gema_pc")):
                res = wm.initialize_desktop_workspace(root=root, migrate_legacy=True)
            self.assertEqual(res["migrated"], [])
            self.assertFalse(os.path.isfile(os.path.join(root, "01_Config", "settings.json")))


if __name__ == "__main__":
    unittest.main()
