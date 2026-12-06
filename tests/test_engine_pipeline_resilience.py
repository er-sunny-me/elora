"""Intelligence pipeline stage isolation (Run 22, roadmap #3 follow-up).

One failing stage used to abort the whole learning event: a crash in the
knowledge-graph ingest, the temporal recorder or the goal linker marked the
event 'failed' and silently threw away everything the later stages would
have learned from the same event. Stages are now isolated — a failure is
logged + recorded in stageErrors, the remaining stages still run, and the
event is 'partial' when something was still learned, 'failed' only when
nothing was.
"""
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.intelligence import UserIntelligenceEngine
from src.memory.memory_store import MemoryVectorStore


def _event_row(db_path, batch_id):
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    row = conn.execute(
        "SELECT status, stage_reached, error_text FROM learning_events WHERE batch_id=?",
        (batch_id,),
    ).fetchone()
    conn.close()
    return dict(row) if row else None


def _count(db_path, table):
    conn = sqlite3.connect(db_path)
    n = int(conn.execute(f"SELECT COUNT(*) FROM [{table}]").fetchone()[0])
    conn.close()
    return n


class TestPipelineStageIsolation(unittest.TestCase):
    def _engine(self, tmp):
        db_path = os.path.join(tmp, "intel.db")
        store = MemoryVectorStore(db_path)
        eng = UserIntelligenceEngine(store, start_worker=False)
        return store, eng, db_path

    def test_clean_event_still_completed_with_empty_stage_errors(self):
        """Regression pin: no failure -> exactly the old behaviour."""
        with tempfile.TemporaryDirectory() as tmp:
            _, eng, db_path = self._engine(tmp)
            res = eng.observe(
                "test", "my goal is to build a voice assistant for coding",
                project="pc_agent", tool_name="hermes", sync=True,
            )
            self.assertTrue(res["ok"])
            self.assertFalse(res["partial"])
            self.assertEqual(res["stageErrors"], {})
            self.assertTrue(res["affected"]["goal_ids"])
            row = _event_row(db_path, res["batchId"])
            self.assertEqual(row["status"], "completed")
            self.assertEqual(row["stage_reached"], "evaluated")
            self.assertEqual(row["error_text"], "")

    def test_kg_failure_leaves_event_partial_and_later_stages_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            _, eng, db_path = self._engine(tmp)
            with patch.object(eng.kg, "ingest_text_and_memory", side_effect=RuntimeError("kg boom")):
                res = eng.observe(
                    "test", "my goal is to build a voice assistant for coding",
                    project="pc_agent", tool_name="hermes", sync=True,
                )
            self.assertTrue(res["ok"])
            self.assertTrue(res["partial"])
            self.assertIn("knowledge_graph", res["stageErrors"])
            self.assertIn("kg boom", res["stageErrors"]["knowledge_graph"])
            # Stages after the failed KG ingest still ran: goal captured,
            # temporal observation recorded, user-model entry written.
            self.assertTrue(res["affected"]["goal_ids"])
            self.assertTrue(res["affected"]["temporal_ids"])
            self.assertTrue(res["affected"]["user_model_ids"])
            self.assertEqual(_count(db_path, "temporal_observations"), 1)
            row = _event_row(db_path, res["batchId"])
            self.assertEqual(row["status"], "partial")
            self.assertEqual(row["stage_reached"], "evaluated")
            self.assertIn("knowledge_graph", row["error_text"])

    def test_temporal_failure_does_not_block_kg_or_goals(self):
        with tempfile.TemporaryDirectory() as tmp:
            _, eng, db_path = self._engine(tmp)
            with patch.object(eng.temporal, "record_observation", side_effect=RuntimeError("temporal boom")):
                res = eng.observe(
                    "test", "my goal is to build a voice assistant for coding",
                    project="pc_agent", tool_name="hermes", sync=True,
                )
            self.assertTrue(res["ok"])
            self.assertTrue(res["partial"])
            self.assertIn("temporal", res["stageErrors"])
            self.assertFalse(res["affected"]["temporal_ids"])
            self.assertEqual(_count(db_path, "temporal_observations"), 0)
            # KG + goals ran despite the stage-5 failure.
            self.assertTrue(res["affected"]["goal_ids"])
            self.assertTrue(res["affected"]["user_model_ids"])
            self.assertEqual(_event_row(db_path, res["batchId"])["status"], "partial")

    def test_goals_failure_does_not_block_temporal_or_user_model(self):
        with tempfile.TemporaryDirectory() as tmp:
            _, eng, db_path = self._engine(tmp)
            with patch.object(
                eng.goals, "detect_explicit_goal_or_link", side_effect=RuntimeError("goals boom")
            ):
                res = eng.observe(
                    "test", "my goal is to build a voice assistant for coding",
                    project="pc_agent", tool_name="hermes", sync=True,
                )
            self.assertTrue(res["ok"])
            self.assertTrue(res["partial"])
            self.assertIn("goals", res["stageErrors"])
            self.assertFalse(res["affected"]["goal_ids"])
            self.assertEqual(_count(db_path, "temporal_observations"), 1)
            self.assertGreaterEqual(_count(db_path, "user_model_entries"), 1)
            self.assertEqual(_event_row(db_path, res["batchId"])["status"], "partial")

    def test_extract_failure_falls_back_to_raw_domain_and_continues(self):
        with tempfile.TemporaryDirectory() as tmp:
            _, eng, db_path = self._engine(tmp)
            with patch.object(eng.orchestrator, "run_subtask", side_effect=RuntimeError("extract boom")):
                res = eng.observe(
                    "test", "fix the python bug in the login handler",
                    project="pc_agent", tool_name="hermes", sync=True,
                )
            self.assertTrue(res["ok"])
            self.assertTrue(res["partial"])
            self.assertIn("extract", res["stageErrors"])
            # Pipeline continued on the raw domain: temporal + user model ran.
            self.assertEqual(_count(db_path, "temporal_observations"), 1)
            self.assertTrue(res["affected"]["user_model_ids"])
            self.assertEqual(_event_row(db_path, res["batchId"])["status"], "partial")

    def test_recommendations_stage_failure_keeps_event_partial(self):
        with tempfile.TemporaryDirectory() as tmp:
            _, eng, db_path = self._engine(tmp)
            # Two clean events first so the third hits obs_count == 3 and the
            # periodic recommendation block actually runs.
            for i in range(2):
                eng.observe("test", f"fix python bug number {i}", project="pc_agent", sync=True)
            fake_change = [{
                "id": 1, "classification": "emerging_pattern", "subject": "coding",
                "domain": "coding", "confidence": 0.8, "summary": "more coding lately",
                "supportCount": 3,
            }]
            with (
                patch.object(eng.temporal, "detect_behaviour_changes", return_value=fake_change),
                patch.object(
                    eng.recommendations, "create_ranked_recommendation",
                    side_effect=RuntimeError("rec boom"),
                ),
            ):
                res = eng.observe("test", "fix python bug number 2", project="pc_agent", sync=True)
            self.assertTrue(res["ok"])
            self.assertTrue(res["partial"])
            self.assertIn("recommendations", res["stageErrors"])
            self.assertEqual(_count(db_path, "temporal_observations"), 3)
            self.assertEqual(_event_row(db_path, res["batchId"])["status"], "partial")

    def test_all_stages_failing_marks_event_failed(self):
        with tempfile.TemporaryDirectory() as tmp:
            _, eng, db_path = self._engine(tmp)
            with (
                patch.object(eng.orchestrator, "run_subtask", side_effect=RuntimeError("extract boom")),
                patch.object(eng.temporal, "record_observation", side_effect=RuntimeError("temporal boom")),
                patch.object(eng.kg, "ingest_text_and_memory", side_effect=RuntimeError("kg boom")),
                patch.object(eng.user_model, "upsert_entry", side_effect=RuntimeError("um boom")),
                patch.object(eng.goals, "detect_explicit_goal_or_link", side_effect=RuntimeError("goals boom")),
            ):
                res = eng.observe("test", "just a plain note with no project", sync=True)
            # Nothing was learned: no project/tool, no goal, no KG ids.
            self.assertFalse(res["ok"])
            self.assertFalse(res["partial"])
            self.assertEqual(
                set(res["stageErrors"]),
                {"extract", "temporal", "knowledge_graph", "goals"},
            )
            self.assertTrue(all(not v for v in res["affected"].values()))
            row = _event_row(db_path, res["batchId"])
            self.assertEqual(row["status"], "failed")
            self.assertEqual(row["stage_reached"], "collected")
            self.assertIn("knowledge_graph", row["error_text"])

    def test_mid_stage_failure_keeps_records_made_before_it(self):
        """A stage that fails halfway keeps what it already wrote: the first
        user-model upsert succeeds, the second throws, and the first id must
        still be in `affected` so rollback can revert it."""
        with tempfile.TemporaryDirectory() as tmp:
            _, eng, db_path = self._engine(tmp)
            orig = eng.user_model.upsert_entry
            calls = {"n": 0}

            def _flaky(*args, **kwargs):
                calls["n"] += 1
                if calls["n"] == 2:
                    raise RuntimeError("um boom")
                return orig(*args, **kwargs)

            with patch.object(eng.user_model, "upsert_entry", side_effect=_flaky):
                res = eng.observe(
                    "test", "fix the python bug in the login handler",
                    project="pc_agent", tool_name="hermes", sync=True,
                )
            self.assertTrue(res["ok"])
            self.assertTrue(res["partial"])
            self.assertIn("user_model", res["stageErrors"])
            self.assertEqual(len(res["affected"]["user_model_ids"]), 1)
            kept_id = res["affected"]["user_model_ids"][0]
            self.assertEqual(_count(db_path, "user_model_entries"), 1)
            conn = sqlite3.connect(db_path)
            row = conn.execute(
                "SELECT id FROM user_model_entries WHERE id=?", (kept_id,)
            ).fetchone()
            conn.close()
            self.assertIsNotNone(row)

    def test_two_stages_fail_both_are_recorded(self):
        with tempfile.TemporaryDirectory() as tmp:
            _, eng, db_path = self._engine(tmp)
            with (
                patch.object(eng.temporal, "record_observation", side_effect=RuntimeError("temporal boom")),
                patch.object(eng.kg, "ingest_text_and_memory", side_effect=RuntimeError("kg boom")),
            ):
                res = eng.observe(
                    "test", "my goal is to build a voice assistant for coding",
                    project="pc_agent", sync=True,
                )
            self.assertTrue(res["ok"])
            self.assertTrue(res["partial"])
            self.assertEqual(set(res["stageErrors"]), {"temporal", "knowledge_graph"})
            # The goal stage still ran after two failures.
            self.assertTrue(res["affected"]["goal_ids"])
            row = _event_row(db_path, res["batchId"])
            self.assertIn("temporal", row["error_text"])
            self.assertIn("knowledge_graph", row["error_text"])


if __name__ == "__main__":
    unittest.main()
