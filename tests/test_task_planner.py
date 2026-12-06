"""Multi-step task planner: ordered execution, context chaining, and
re-planning on failure (retry / substitute / skip / abort).

Run 23 — roadmap #3 (intelligence layer). All tests are offline: the real
orchestrator runs local-only subtasks, so no network or API key is needed.
"""
import os
import sys
import tempfile
import time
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


class TestPlannerProgress(unittest.TestCase):
    """Run 31: live step-progress events — the dashboard's side channel.

    The report is unchanged; the callback only observes. Events are
    JSON-safe dicts: ``plan_started`` once, then ``step_started`` /
    ``step_finished`` per step (an alternative attempt gets its own
    ``step_started`` with an ``alternative`` key), and ``step_finished``
    with status ``"not_run"`` for steps an abort never reached. A
    callback that raises must never break the plan.
    """

    def setUp(self):
        self.planner = TaskPlanner(IntelligenceModelOrchestrator())
        self.planner.sleep_fn = lambda s: None
        self.events = []
        self.cb = self.events.append

    def _kinds(self):
        return [(e["event"], e.get("step"), e.get("status")) for e in self.events]

    def test_happy_path_emits_ordered_events(self):
        out = self.planner.run_plan(
            "progress check",
            [
                _step("first", _local("a", confidence=0.9)),
                _step("second", _local("b", confidence=0.7)),
            ],
            on_step_progress=self.cb,
        )
        self.assertTrue(out["ok"], out)
        started = self.events[0]
        self.assertEqual(started["event"], "plan_started")
        self.assertEqual(started["steps"], ["first", "second"])
        self.assertEqual(started["total"], 2)
        self.assertEqual(
            self._kinds(),
            [
                ("plan_started", None, None),
                ("step_started", "first", None),
                ("step_finished", "first", "ok"),
                ("step_started", "second", None),
                ("step_finished", "second", "ok"),
            ],
        )
        finished = [e for e in self.events if e["event"] == "step_finished"]
        self.assertEqual([e["attempts"] for e in finished], [1, 1])
        self.assertEqual([e["confidence"] for e in finished], [0.9, 0.7])
        self.assertEqual([e["index"] for e in finished], [0, 1])
        self.assertTrue(all(e["total"] == 2 for e in finished))
        # Run 32: each finish carries its latency — the SAME number the
        # finished report stores, so the live panel and the report can
        # never disagree about how long a step took.
        for event, step in zip(finished, out["steps"]):
            self.assertIsInstance(event.get("latencyMs"), float)
            self.assertGreaterEqual(event["latencyMs"], 0.0)
            self.assertEqual(event["latencyMs"], step["latencyMs"])

    def test_step_started_carries_started_at_ms(self):
        # Run 33: each step_started carries the wall-clock start of that
        # attempt, so the panel can show the running step's live elapsed
        # time. Finishes carry latencyMs instead — no start stamp there.
        before = int(time.time() * 1000)
        out = self.planner.run_plan(
            "elapsed check",
            [
                _step("first", _local("a", confidence=0.9)),
                _step("second", _local("b", confidence=0.7)),
            ],
            on_step_progress=self.cb,
        )
        after = int(time.time() * 1000)
        self.assertTrue(out["ok"], out)
        starts = [e for e in self.events if e["event"] == "step_started"]
        self.assertEqual(len(starts), 2)
        for event in starts:
            stamp = event.get("startedAtMs")
            self.assertIsInstance(stamp, int)
            self.assertGreaterEqual(stamp, before)
            self.assertLessEqual(stamp, after)
        # Attempts start in order — the second step cannot have started
        # before the first.
        self.assertLessEqual(starts[0]["startedAtMs"], starts[1]["startedAtMs"])
        finished = [e for e in self.events if e["event"] == "step_finished"]
        self.assertTrue(all("startedAtMs" not in e for e in finished))

    def test_abort_marks_unrun_steps_not_run(self):
        out = self.planner.run_plan(
            "abort check",
            [
                _step("boom", _local("a", fail_times=99), retries=0),
                _step("never", _local("b")),
            ],
            on_step_progress=self.cb,
        )
        self.assertEqual(out["status"], "failed")
        self.assertEqual(
            self._kinds(),
            [
                ("plan_started", None, None),
                ("step_started", "boom", None),
                ("step_finished", "boom", "failed"),
                ("step_finished", "never", "not_run"),
            ],
        )
        self.assertEqual(self.events[-1]["attempts"], 0)
        self.assertIsNotNone(self.events[2]["error"])
        # Run 32: the failed step reports the time it spent failing; the
        # step that never ran reports 0.0 — it took no time at all.
        self.assertIsInstance(self.events[2].get("latencyMs"), float)
        self.assertGreaterEqual(self.events[2]["latencyMs"], 0.0)
        self.assertEqual(self.events[-1].get("latencyMs"), 0.0)

    def test_substitute_emits_alternative_start_and_substituted_finish(self):
        out = self.planner.run_plan(
            "substitute check",
            [
                _step(
                    "flaky",
                    _local("a", fail_times=99),
                    retries=0,
                    alternatives=[_step("steady", _local("b", confidence=0.8))],
                ),
            ],
            on_step_progress=self.cb,
        )
        self.assertEqual(out["status"], "partial")
        self.assertEqual(
            self._kinds(),
            [
                ("plan_started", None, None),
                ("step_started", "flaky", None),
                ("step_started", "flaky", None),
                ("step_finished", "flaky", "substituted"),
            ],
        )
        alt_start = self.events[2]
        self.assertEqual(alt_start.get("alternative"), "steady")
        finished = self.events[-1]
        self.assertEqual(finished["usedAlternative"], "steady")
        self.assertEqual(finished["confidence"], 0.8)
        # Run 33: a substitute attempt re-starts the clock — both starts
        # carry a stamp, and the alternative's is not older than the
        # primary attempt's.
        starts = [e for e in self.events if e["event"] == "step_started"]
        self.assertEqual(len(starts), 2)
        for event in starts:
            self.assertIsInstance(event.get("startedAtMs"), int)
        self.assertLessEqual(starts[0]["startedAtMs"], starts[1]["startedAtMs"])

    def test_optional_skip_event(self):
        out = self.planner.run_plan(
            "skip check",
            [
                _step("optional", _local("a", fail_times=99), retries=0, required=False),
                _step("after", _local("b")),
            ],
            on_step_progress=self.cb,
        )
        self.assertEqual(out["status"], "partial")
        self.assertEqual(
            self._kinds(),
            [
                ("plan_started", None, None),
                ("step_started", "optional", None),
                ("step_finished", "optional", "skipped"),
                ("step_started", "after", None),
                ("step_finished", "after", "ok"),
            ],
        )

    def test_raising_callback_cannot_break_plan(self):
        def boom(event):
            raise RuntimeError("callback exploded")

        out = self.planner.run_plan(
            "callback check",
            [_step("only", _local("a", confidence=0.9))],
            on_step_progress=boom,
        )
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["status"], "completed")

    def test_no_callback_changes_nothing(self):
        out = self.planner.run_plan("no callback", [_step("only", _local("a"))])
        self.assertTrue(out["ok"], out)
        self.assertEqual(self.events, [])

    def test_plan_goal_passes_callback_through(self):
        class _StubDecomposer:
            def decompose(self, goal):
                return {
                    "ok": True,
                    "goal": goal,
                    "steps": [
                        {"name": "alpha", "input": "do alpha"},
                        {"name": "beta", "input": "do beta"},
                    ],
                    "source": "stub",
                    "confidence": 0.9,
                    "error": None,
                }

        planner = TaskPlanner(IntelligenceModelOrchestrator(), decomposer=_StubDecomposer())
        planner.sleep_fn = lambda s: None
        out = planner.plan_goal(
            "stub goal",
            handlers={"alpha": _local("a"), "beta": _local("b")},
            on_step_progress=self.cb,
        )
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["decomposition"]["source"], "stub")
        self.assertEqual(
            self._kinds(),
            [
                ("plan_started", None, None),
                ("step_started", "alpha", None),
                ("step_finished", "alpha", "ok"),
                ("step_started", "beta", None),
                ("step_finished", "beta", "ok"),
            ],
        )

    def test_failed_decomposition_emits_no_events(self):
        class _FailingDecomposer:
            def decompose(self, goal):
                return {
                    "ok": False,
                    "goal": goal,
                    "steps": [],
                    "source": None,
                    "confidence": None,
                    "error": "cannot decompose",
                }

        planner = TaskPlanner(IntelligenceModelOrchestrator(), decomposer=_FailingDecomposer())
        out = planner.plan_goal("undecomposable", on_step_progress=self.cb)
        self.assertEqual(out["status"], "failed")
        self.assertEqual(self.events, [])


if __name__ == "__main__":
    unittest.main()
