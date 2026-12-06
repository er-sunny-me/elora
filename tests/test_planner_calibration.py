"""Planner step outcomes feed the uncertainty calibration loop (Run 24,
roadmap #3 follow-up — Run 23 limitation (9)).

Before this run the planner reported per-step confidence in the plan
summary and nowhere else: the numbers never reached
``prediction_evaluations``, so ``get_calibration_stats`` / the recalibration
loop had no idea whether the planner's confidence meant anything. Now each
finished step is recorded as a prediction outcome ("this step will
complete, with this confidence"), and the quality report carries the
planner-only calibration stats separately from the global ones.

All tests are offline: the real orchestrator runs local-only subtasks, and
the real uncertainty engine writes to a temp SQLite store.
"""
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.intelligence import UserIntelligenceEngine
from src.intelligence.orchestrator import IntelligenceModelOrchestrator
from src.intelligence.planner import TaskPlanner
from src.memory.memory_store import MemoryVectorStore


def _local(tag="ok", confidence=None, fail_times=0):
    """Local step fn: raises `fail_times` times, then returns a result dict."""
    state = {"n": 0}

    def fn(txt):
        state["n"] += 1
        if state["n"] <= fail_times:
            raise RuntimeError(f"boom {state['n']}")
        out = {"tag": tag, "len": len(txt)}
        if confidence is not None:
            out["confidence"] = confidence
        return out

    fn.calls = state
    return fn


def _step(name, fn, **kw):
    spec = {"name": name, "local_fn": fn}
    spec.update(kw)
    return spec


class _FakeRecorder:
    """Duck-typed calibration sink capturing record_prediction_outcome calls."""

    def __init__(self, fail=False):
        self.calls = []
        self.fail = fail

    def record_prediction_outcome(self, **kw):
        if self.fail:
            raise RuntimeError("recorder is down")
        self.calls.append(kw)
        return len(self.calls)


def _eval_rows(db_path, prediction_type=None):
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    if prediction_type:
        rows = conn.execute(
            "SELECT * FROM prediction_evaluations WHERE prediction_type=? ORDER BY id",
            (prediction_type,),
        ).fetchall()
    else:
        rows = conn.execute("SELECT * FROM prediction_evaluations ORDER BY id").fetchall()
    conn.close()
    return [dict(r) for r in rows]


class TestPlannerRecordsOutcomes(unittest.TestCase):
    def _planner(self, recorder=None):
        planner = TaskPlanner(IntelligenceModelOrchestrator(), uncertainty=recorder)
        planner.sleep_fn = lambda s: None
        return planner

    def test_ok_step_recorded_as_correct_with_its_confidence(self):
        rec = _FakeRecorder()
        out = self._planner(rec).run_plan(
            "do it",
            [_step("fetch", _local("a", confidence=0.8)), _step("write", _local("b", confidence=0.6))],
        )
        self.assertTrue(out["ok"], out)
        self.assertEqual(len(rec.calls), 2)
        first = rec.calls[0]
        self.assertEqual(first["prediction_type"], "planner_step")
        self.assertEqual(first["subject"], "fetch")
        self.assertEqual(first["predicted_outcome"], "step completes")
        self.assertEqual(first["actual_outcome"], "ok")
        self.assertEqual(first["stated_confidence"], 0.8)
        self.assertTrue(first["was_correct"])
        self.assertEqual(rec.calls[1]["stated_confidence"], 0.6)

    def test_failed_required_step_recorded_as_incorrect(self):
        rec = _FakeRecorder()
        planner = self._planner(rec)
        out = planner.run_plan(
            "do it",
            [_step("fetch", _local("a", confidence=0.9)), _step("explode", _local("b", fail_times=99), retries=0)],
        )
        self.assertFalse(out["ok"], out)
        self.assertEqual(out["status"], "failed")
        self.assertEqual(len(rec.calls), 2)
        failed = rec.calls[1]
        self.assertEqual(failed["subject"], "explode")
        self.assertEqual(failed["actual_outcome"], "failed")
        self.assertFalse(failed["was_correct"])
        # A failed step states no confidence of its own (its local fn raised),
        # so it is recorded at its escalation bar — the confidence the plan
        # implicitly predicted when it dispatched the step.
        self.assertEqual(failed["stated_confidence"], 0.55)
        self.assertEqual(planner.get_stats()["outcomesRecorded"], 2)

    def test_failed_step_with_strict_bar_records_that_bar(self):
        rec = _FakeRecorder()
        self._planner(rec).run_plan(
            "do it",
            [_step("explode", _local("b", fail_times=99), retries=0, escalate_below=0.9)],
        )
        self.assertEqual(len(rec.calls), 1)
        self.assertEqual(rec.calls[0]["stated_confidence"], 0.9)
        self.assertFalse(rec.calls[0]["was_correct"])

    def test_failed_step_that_opted_out_of_escalation_is_not_recorded(self):
        rec = _FakeRecorder()
        self._planner(rec).run_plan(
            "do it",
            [_step("explode", _local("b", fail_times=99), retries=0, escalate_below=None)],
        )
        self.assertEqual(rec.calls, [])

    def test_skipped_optional_step_recorded_as_incorrect(self):
        rec = _FakeRecorder()
        out = self._planner(rec).run_plan(
            "do it",
            [
                _step("fetch", _local("a", confidence=0.9)),
                _step("nice_to_have", _local("b", fail_times=99), retries=0, required=False),
                _step("write", _local("c", confidence=0.7)),
            ],
        )
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["status"], "partial")
        self.assertEqual(len(rec.calls), 3)
        skipped = rec.calls[1]
        self.assertEqual(skipped["subject"], "nice_to_have")
        self.assertEqual(skipped["actual_outcome"], "skipped")
        self.assertFalse(skipped["was_correct"])
        self.assertEqual(skipped["stated_confidence"], 0.55)

    def test_substituted_step_recorded_as_correct_under_original_name(self):
        rec = _FakeRecorder()
        out = self._planner(rec).run_plan(
            "do it",
            [
                _step(
                    "fetch",
                    _local("a", fail_times=99),
                    retries=0,
                    alternatives=[_step("fetch_alt", _local("alt", confidence=0.75), retries=0)],
                ),
            ],
        )
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["status"], "partial")
        self.assertEqual(len(rec.calls), 1)
        sub = rec.calls[0]
        # The step's work got done (via the alternative), so the prediction
        # that the step completes was right — recorded under the original name.
        self.assertEqual(sub["subject"], "fetch")
        self.assertEqual(sub["actual_outcome"], "substituted")
        self.assertTrue(sub["was_correct"])
        self.assertEqual(sub["stated_confidence"], 0.75)

    def test_not_run_steps_are_not_recorded(self):
        rec = _FakeRecorder()
        out = self._planner(rec).run_plan(
            "do it",
            [
                _step("explode", _local("a", fail_times=99), retries=0),
                _step("never_runs", _local("b", confidence=0.9)),
            ],
        )
        self.assertEqual(out["status"], "failed")
        self.assertEqual([r["status"] for r in out["steps"]], ["failed", "not_run"])
        self.assertEqual(len(rec.calls), 1)
        self.assertEqual(rec.calls[0]["subject"], "explode")

    def test_step_without_confidence_recorded_at_its_bar(self):
        rec = _FakeRecorder()
        out = self._planner(rec).run_plan(
            "do it",
            [_step("vague", _local("a")), _step("sure", _local("b", confidence=0.5))],
        )
        self.assertTrue(out["ok"], out)
        # The step that stated a confidence is recorded at it; the one that
        # stated none is recorded at its bar (0.55), not skipped — skipping
        # it would censor successes without a stated confidence.
        self.assertEqual(len(rec.calls), 2)
        self.assertEqual(rec.calls[0]["subject"], "vague")
        self.assertEqual(rec.calls[0]["stated_confidence"], 0.55)
        self.assertTrue(rec.calls[0]["was_correct"])
        self.assertEqual(rec.calls[1]["stated_confidence"], 0.5)

    def test_broken_recorder_never_fails_a_plan(self):
        rec = _FakeRecorder(fail=True)
        planner = self._planner(rec)
        out = planner.run_plan("do it", [_step("fetch", _local("a", confidence=0.8))])
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["status"], "completed")
        self.assertEqual(planner.get_stats()["outcomesRecorded"], 0)

    def test_no_recorder_means_no_recording_but_plan_still_works(self):
        planner = self._planner(None)
        out = planner.run_plan("do it", [_step("fetch", _local("a", confidence=0.8))])
        self.assertTrue(out["ok"], out)
        self.assertEqual(planner.get_stats()["outcomesRecorded"], 0)

    def test_validation_failure_records_nothing(self):
        rec = _FakeRecorder()
        planner = self._planner(rec)
        with self.assertRaises(ValueError):
            planner.run_plan("do it", [_step("bad", "not-a-callable")])
        self.assertEqual(rec.calls, [])
        self.assertEqual(planner.get_stats()["plans"], 0)


class TestEngineWiresPlannerToCalibration(unittest.TestCase):
    def _engine(self, tmp):
        db_path = os.path.join(tmp, "intel.db")
        store = MemoryVectorStore(db_path)
        eng = UserIntelligenceEngine(store, start_worker=False)
        return eng, db_path

    def test_engine_run_plan_writes_prediction_evaluations(self):
        with tempfile.TemporaryDirectory() as tmp:
            eng, db_path = self._engine(tmp)
            # The engine's planner must be the one wired to its uncertainty engine.
            self.assertIs(eng.planner.uncertainty, eng.uncertainty)
            out = eng.run_plan(
                "do it",
                [
                    _step("fetch", _local("a", confidence=0.9)),
                    _step("explode", _local("b", fail_times=99), retries=0, required=False),
                ],
            )
            self.assertTrue(out["ok"], out)
            rows = _eval_rows(db_path, "planner_step")
            self.assertEqual(len(rows), 2)
            self.assertEqual([r["subject"] for r in rows], ["fetch", "explode"])
            self.assertEqual([r["was_correct"] for r in rows], [1, 0])
            self.assertAlmostEqual(rows[0]["stated_confidence"], 0.9)
            # The failed step stated no confidence; it is recorded at its bar.
            self.assertAlmostEqual(rows[1]["stated_confidence"], 0.55)

    def test_quality_report_carries_planner_only_calibration(self):
        with tempfile.TemporaryDirectory() as tmp:
            eng, db_path = self._engine(tmp)
            # A non-planner prediction must not leak into the planner stats.
            eng.uncertainty.record_prediction_outcome(
                prediction_type="recommendation",
                subject="rec-1",
                predicted_outcome="user accepts",
                stated_confidence=0.7,
                actual_outcome="accepted",
                was_correct=True,
            )
            eng.run_plan("do it", [_step("fetch", _local("a", confidence=0.4))])
            report = eng.get_quality_report()
            planner_cal = report["plannerCalibration"]
            self.assertEqual(planner_cal["evaluatedCount"], 1)
            self.assertEqual(planner_cal["accuracy"], 1.0)
            self.assertAlmostEqual(planner_cal["meanStatedConfidence"], 0.4)
            # Global calibration still counts both prediction types.
            self.assertEqual(report["calibration"]["evaluatedCount"], 2)
            # And the type filter on the raw stats agrees.
            other = eng.uncertainty.get_calibration_stats(prediction_type="recommendation")
            self.assertEqual(other["evaluatedCount"], 1)

    def test_planner_calibration_empty_before_any_plan(self):
        with tempfile.TemporaryDirectory() as tmp:
            eng, _ = self._engine(tmp)
            report = eng.get_quality_report()
            self.assertEqual(report["plannerCalibration"]["evaluatedCount"], 0)
            self.assertIsNone(report["plannerCalibration"]["accuracy"])


if __name__ == "__main__":
    unittest.main()
