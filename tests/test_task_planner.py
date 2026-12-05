"""Multi-step task planner: ordered execution, context chaining, and
re-planning on failure (retry / substitute / skip / abort).

Run 23 — roadmap #3 (intelligence layer). All tests are offline: the real
orchestrator runs local-only subtasks, so no network or API key is needed.
"""
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from intelligence import UserIntelligenceEngine
from intelligence.orchestrator import IntelligenceModelOrchestrator
from intelligence.planner import TaskPlanner
from memory_store import MemoryVectorStore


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


class _StubOrchestrator:
    """Duck-typed orchestrator returning scripted subtask results."""

    def __init__(self, script):
        self.script = list(script)
        self.calls = []

    def run_subtask(self, capability, text, local_fn, **kw):
        self.calls.append((capability, text, kw))
        if not self.script:
            return {"ok": False, "error": "script exhausted", "provider": "stub"}
        return self.script.pop(0)


class TestPlannerHappyPath(unittest.TestCase):
    def setUp(self):
        self.planner = TaskPlanner(IntelligenceModelOrchestrator())
        self.sleeps = []
        self.planner.sleep_fn = self.sleeps.append

    def test_steps_run_in_order_and_chain_context(self):
        seen = {}

        def second_fn(txt):
            seen["input"] = txt
            return {"tag": "second", "len": len(txt)}

        out = self.planner.run_plan(
            "greet then summarise",
            [
                _step("greet", _local("hello", confidence=0.9)),
                _step("summarise", second_fn, input=lambda ctx: f"first said {ctx['greet']['tag']}"),
            ],
        )
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["status"], "completed")
        self.assertEqual([s["name"] for s in out["steps"]], ["greet", "summarise"])
        self.assertEqual(out["results"]["greet"]["tag"], "hello")
        self.assertEqual(out["results"]["summarise"]["tag"], "second")
        self.assertIn("first said hello", seen["input"])
        self.assertEqual(out["steps"][0]["provider"], "local_heuristic")
        self.assertEqual(out["steps"][0]["attempts"], 1)
        self.assertEqual(out["replans"], [])
        self.assertEqual(out["context"], out["results"])

    def test_confidence_summary_flags_low_steps(self):
        out = self.planner.run_plan(
            "confidence check",
            [
                _step("sure", _local("a", confidence=0.9)),
                _step("unsure", _local("b", confidence=0.4)),
            ],
        )
        self.assertEqual(out["status"], "completed")
        self.assertEqual(out["minConfidence"], 0.4)
        self.assertEqual(out["meanConfidence"], 0.65)
        self.assertEqual(out["lowConfidenceSteps"], ["unsure"])

    def test_low_confidence_uses_each_steps_own_bar(self):
        out = self.planner.run_plan(
            "custom bars",
            [
                _step("strict", _local("a", confidence=0.9), escalate_below=0.95),
                _step("lenient", _local("b", confidence=0.4), escalate_below=0.3),
            ],
        )
        self.assertEqual(out["status"], "completed")
        # 0.9 is below the strict bar (escalation attempted, no keys offline,
        # local result kept) but 0.4 clears the lenient bar.
        self.assertEqual(out["lowConfidenceSteps"], ["strict"])
        self.assertEqual(out["steps"][0]["provider"], "local_heuristic_fallback")
        self.assertEqual(out["steps"][1]["provider"], "local_heuristic")

    def test_no_confidence_steps_report_none(self):
        out = self.planner.run_plan("plain", [_step("a", _local("x"))])
        self.assertIsNone(out["minConfidence"])
        self.assertIsNone(out["meanConfidence"])
        self.assertEqual(out["lowConfidenceSteps"], [])


class TestPlannerReplanning(unittest.TestCase):
    def setUp(self):
        self.planner = TaskPlanner(IntelligenceModelOrchestrator())
        self.sleeps = []
        self.planner.sleep_fn = self.sleeps.append

    def test_retry_then_success(self):
        fn = _local("recovered", fail_times=1)
        out = self.planner.run_plan("flaky step", [_step("flaky", fn, retries=1)])
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["status"], "completed")
        self.assertEqual(out["steps"][0]["status"], "ok")
        self.assertEqual(out["steps"][0]["attempts"], 2)
        self.assertEqual(fn.calls["n"], 2)
        self.assertEqual(len(self.sleeps), 1)  # one backoff sleep between attempts
        self.assertEqual(len(out["replans"]), 1)
        self.assertEqual(out["replans"][0]["action"], "retry")

    def test_zero_retries_means_single_attempt(self):
        fn = _local("x", fail_times=5)
        out = self.planner.run_plan("no retry", [_step("once", fn, retries=0)])
        self.assertFalse(out["ok"])
        self.assertEqual(out["steps"][0]["attempts"], 1)
        self.assertEqual(out["replans"][0]["action"], "abort")
        self.assertEqual(self.sleeps, [])

    def test_substitute_on_failure_keeps_original_name(self):
        out = self.planner.run_plan(
            "primary dead, fallback alive",
            [
                _step(
                    "fetch",
                    _local("dead", fail_times=99),
                    retries=0,
                    alternatives=[_step("fetch_local", _local("fallback", confidence=0.8), retries=0)],
                ),
                _step("use", _local("used"), input=lambda ctx: f"got {ctx['fetch']['tag']}"),
            ],
        )
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["status"], "partial")
        self.assertEqual(out["steps"][0]["status"], "substituted")
        self.assertEqual(out["steps"][0]["usedAlternative"], "fetch_local")
        # Downstream steps see the result under the ORIGINAL step name.
        self.assertEqual(out["results"]["fetch"]["tag"], "fallback")
        self.assertEqual(out["results"]["use"]["tag"], "used")
        actions = [r["action"] for r in out["replans"]]
        self.assertIn("substitute", actions)

    def test_optional_step_skipped_and_plan_continues(self):
        out = self.planner.run_plan(
            "optional garnish",
            [
                _step("main", _local("done")),
                _step("garnish", _local("x", fail_times=99), required=False, retries=0),
                _step("serve", _local("served")),
            ],
        )
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["status"], "partial")
        self.assertEqual(out["steps"][1]["status"], "skipped")
        self.assertEqual(out["steps"][2]["status"], "ok")
        self.assertIsNone(out["results"]["garnish"])
        self.assertNotIn("garnish", out["context"])
        self.assertEqual(out["replans"][-1]["action"], "skip")
        self.assertEqual(self.planner.stats["stepsSkipped"], 1)

    def test_required_failure_aborts_and_keeps_earlier_results(self):
        out = self.planner.run_plan(
            "hard dependency",
            [
                _step("first", _local("kept", confidence=0.95)),
                _step("hard", _local("x", fail_times=99), retries=0),
                _step("later", _local("never")),
            ],
        )
        self.assertFalse(out["ok"])
        self.assertEqual(out["status"], "failed")
        self.assertEqual(out["steps"][0]["status"], "ok")
        self.assertEqual(out["steps"][1]["status"], "failed")
        self.assertIn("boom", out["steps"][1]["error"])
        self.assertEqual(out["steps"][2]["status"], "not_run")
        self.assertEqual(out["steps"][2]["attempts"], 0)
        # Completed work is kept, not thrown away.
        self.assertEqual(out["results"]["first"]["tag"], "kept")
        self.assertIsNone(out["results"]["later"])
        self.assertIsNotNone(out["error"])
        self.assertEqual(out["replans"][-1]["action"], "abort")

    def test_all_alternatives_fail_required_aborts(self):
        out = self.planner.run_plan(
            "no way through",
            [
                _step(
                    "fetch",
                    _local("x", fail_times=99),
                    retries=0,
                    alternatives=[_step("alt1", _local("y", fail_times=99), retries=0)],
                ),
            ],
        )
        self.assertFalse(out["ok"])
        self.assertEqual(out["status"], "failed")
        actions = [r["action"] for r in out["replans"]]
        self.assertIn("substitute_failed", actions)
        self.assertIn("abort", actions)

    def test_optional_with_failed_alternative_skips(self):
        out = self.planner.run_plan(
            "optional with dead fallback",
            [
                _step(
                    "nice",
                    _local("x", fail_times=99),
                    required=False,
                    retries=0,
                    alternatives=[_step("alt", _local("y", fail_times=99), retries=0)],
                ),
                _step("core", _local("core")),
            ],
        )
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["status"], "partial")
        self.assertEqual(out["steps"][0]["status"], "skipped")
        self.assertEqual(out["steps"][1]["status"], "ok")

    def test_input_callable_failure_is_a_step_failure_not_a_crash(self):
        def bad_input(ctx):
            raise KeyError("missing step")

        out = self.planner.run_plan(
            "bad input",
            [_step("broken", _local("x"), input=bad_input), _step("later", _local("y"))],
        )
        self.assertFalse(out["ok"])
        self.assertEqual(out["status"], "failed")
        self.assertEqual(out["steps"][0]["status"], "failed")
        self.assertIn("input callable failed", out["steps"][0]["error"])
        self.assertEqual(out["steps"][1]["status"], "not_run")


class TestPlannerValidation(unittest.TestCase):
    def setUp(self):
        self.planner = TaskPlanner(IntelligenceModelOrchestrator())

    def test_validation_errors_raise_before_anything_runs(self):
        fn = _local("x")
        bad_plans = [
            ("", [_step("a", fn)]),
            ("  ", [_step("a", fn)]),
            (None, [_step("a", fn)]),
            ("g", []),
            ("g", "not a list"),
            ("g", [_step("a", fn), _step("a", fn)]),  # duplicate name
            ("g", [{"name": "a"}]),  # no local_fn
            ("g", [{"local_fn": fn}]),  # no name
            ("g", ["not a dict"]),
            ("g", [_step("a", fn, retries=-1)]),
            ("g", [_step("a", fn, retries=1.5)]),
            ("g", [_step("a", fn, required="yes")]),
            ("g", [_step("a", fn, input=123)]),
            (
                "g",
                [
                    _step(
                        "a",
                        fn,
                        alternatives=[_step("b", fn, alternatives=[_step("c", fn)])],
                    )
                ],
            ),  # nested alternatives
        ]
        for goal, steps in bad_plans:
            with self.assertRaises(ValueError, msg=f"goal={goal!r} steps={steps!r}"):
                self.planner.run_plan(goal, steps)
        self.assertEqual(self.planner.stats["plans"], 0)


class TestPlannerProvidersAndStats(unittest.TestCase):
    def test_stub_orchestrator_provider_and_confidence_recorded(self):
        stub = _StubOrchestrator(
            [
                {"ok": True, "provider": "mercury", "result": {"tag": "cloud", "confidence": 0.72}},
                {"ok": False, "error": "cloud down", "provider": "gemini"},
            ]
        )
        planner = TaskPlanner(stub)
        out = planner.run_plan(
            "stubbed",
            [
                _step("cloudy", _local("x")),
                _step("down", _local("y"), retries=0),
            ],
        )
        self.assertEqual(out["status"], "failed")
        self.assertEqual(out["steps"][0]["provider"], "mercury")
        self.assertEqual(out["steps"][0]["confidence"], 0.72)
        self.assertEqual(out["steps"][1]["provider"], "gemini")
        self.assertEqual(out["steps"][1]["error"], "cloud down")
        self.assertEqual(stub.calls[0][0], "context_analysis")  # default capability

    def test_stats_accumulate_across_plans(self):
        planner = TaskPlanner(IntelligenceModelOrchestrator())
        planner.sleep_fn = lambda s: None
        planner.run_plan("ok", [_step("a", _local("x"))])
        planner.run_plan(
            "partial",
            [_step("a", _local("x")), _step("b", _local("y", fail_times=99), required=False, retries=0)],
        )
        planner.run_plan("fail", [_step("a", _local("y", fail_times=99), retries=0)])
        stats = planner.get_stats()
        self.assertEqual(stats["plans"], 3)
        self.assertEqual(stats["completed"], 1)
        self.assertEqual(stats["partial"], 1)
        self.assertEqual(stats["failed"], 1)
        self.assertEqual(stats["stepsRun"], 4)
        self.assertEqual(stats["stepsSkipped"], 1)
        self.assertGreater(stats["replans"], 0)


class TestPlannerEngineWiring(unittest.TestCase):
    def test_engine_run_plan_and_quality_report(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = MemoryVectorStore(os.path.join(tmp, "plan.db"))
            eng = UserIntelligenceEngine(store, start_worker=False)
            eng.planner.sleep_fn = lambda s: None
            out = eng.run_plan(
                "engine plan",
                [_step("a", _local("x", confidence=0.9)), _step("b", _local("y"), input=lambda c: "ok")],
            )
            self.assertTrue(out["ok"], out)
            self.assertEqual(out["status"], "completed")
            report = eng.get_quality_report()
            self.assertEqual(report["planner"]["plans"], 1)
            self.assertEqual(report["planner"]["completed"], 1)


if __name__ == "__main__":
    unittest.main()
