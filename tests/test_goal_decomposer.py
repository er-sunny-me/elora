"""Goal -> steps decomposition for the planner (Run 25, roadmap #3
follow-up — Run 24 limitation (8)).

Before this run the planner only ran caller-supplied steps: it could not
turn a plain goal string into a plan. Now ``GoalDecomposer`` does that —
a template library for common goal shapes, an LLM fallback for the rest
(strictly validated JSON, rejected whole on any defect), and an honest
``ok: False`` when neither source works instead of vacuous filler steps.
``TaskPlanner.plan_goal`` binds the decomposed steps to caller handlers
and runs them; a step with no handler fails honestly, naming the step.

All tests are offline: template tests use the real decomposer with a stub
orchestrator that must never be called, and the LLM-path tests script the
stub's subtask replies.
"""
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.intelligence import UserIntelligenceEngine
from src.intelligence.goal_decomposer import GoalDecomposer
from src.intelligence.orchestrator import IntelligenceModelOrchestrator
from src.intelligence.planner import TaskPlanner
from src.memory.memory_store import MemoryVectorStore


class _StubOrchestrator:
    """Duck-typed orchestrator: scripted run_subtask replies, call log."""

    def __init__(self, script=None):
        self.script = list(script or [])
        self.calls = []

    def run_subtask(self, capability, text, local_fn, **kw):
        self.calls.append({"capability": capability, "text": text, "kw": kw})
        if not self.script:
            # No LLM available: mirror the real orchestrator's fallback.
            return {
                "ok": True,
                "provider": "local_heuristic_fallback",
                "result": local_fn(text),
            }
        return self.script.pop(0)


def _llm_reply(text, provider="gemini"):
    return {"ok": True, "provider": provider, "result": {"text": text}}


def _handler(tag="done", confidence=None):
    def fn(txt):
        out = {"tag": tag, "len": len(txt)}
        if confidence is not None:
            out["confidence"] = confidence
        return out

    return fn


class TestTemplateDecomposition(unittest.TestCase):
    def setUp(self):
        self.stub = _StubOrchestrator()
        self.dec = GoalDecomposer(self.stub)

    def test_research_goal_uses_template_and_never_calls_llm(self):
        out = self.dec.decompose("research quantum computing breakthroughs")
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["source"], "template")
        self.assertEqual(out["confidence"], 0.85)
        self.assertEqual(
            [s["name"] for s in out["steps"]],
            ["gather_sources", "extract_facts", "write_summary"],
        )
        self.assertTrue(all("quantum computing breakthroughs" in s["input"] for s in out["steps"]))
        self.assertEqual(self.stub.calls, [])

    def test_research_variants_match(self):
        for goal in (
            "find out about the new metro line",
            "tell me about black holes",
            "what is photosynthesis",
            "investigate why the build is slow",
        ):
            out = self.dec.decompose(goal)
            self.assertTrue(out["ok"], goal)
            self.assertEqual(out["source"], "template")
            self.assertEqual(out["steps"][0]["name"], "gather_sources")

    def test_organize_goal_steps(self):
        out = self.dec.decompose("organize the Downloads folder")
        self.assertTrue(out["ok"], out)
        self.assertEqual(
            [s["name"] for s in out["steps"]],
            ["scan_target", "group_items", "apply_changes", "verify_result"],
        )
        self.assertFalse(out["steps"][-1]["required"])  # verify is optional
        self.assertTrue(out["steps"][2]["required"])
        self.assertIn("Downloads folder", out["steps"][0]["input"])

    def test_summarize_goal_wins_over_write(self):
        out = self.dec.decompose("write a summary of the meeting notes")
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["steps"][0]["name"], "collect_material")

    def test_write_goal_steps(self):
        out = self.dec.decompose("create a birthday note for mum")
        self.assertTrue(out["ok"], out)
        self.assertEqual(
            [s["name"] for s in out["steps"]],
            ["outline_content", "draft_content", "save_file", "verify_file"],
        )

    def test_download_goal_steps(self):
        out = self.dec.decompose("download the latest invoice pdf")
        self.assertTrue(out["ok"], out)
        self.assertEqual(
            [s["name"] for s in out["steps"]],
            ["resolve_source", "download", "verify_download"],
        )

    def test_compare_goal_uses_template_and_never_calls_llm(self):
        out = self.dec.decompose("compare Gemini 4 with Claude Opus 5.5")
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["source"], "template")
        self.assertEqual(out["confidence"], 0.85)
        self.assertEqual(
            [s["name"] for s in out["steps"]],
            ["gather_sources", "extract_facts", "compare_items", "present_comparison"],
        )
        self.assertTrue(all("Gemini 4" in s["input"] and "Claude Opus 5.5" in s["input"] for s in out["steps"]))
        self.assertEqual(self.stub.calls, [])

    def test_compare_variants_match(self):
        for goal, a, b in (
            ("compare salt and pepper", "salt", "pepper"),
            ("Gemini vs Claude", "Gemini", "Claude"),
            ("compare Gemini vs Claude", "Gemini", "Claude"),
            ("Kimi K3 versus Gemini 4 Neon", "Kimi K3", "Gemini 4 Neon"),
            ("compare VS Code with Cursor", "VS Code", "Cursor"),
        ):
            out = self.dec.decompose(goal)
            self.assertTrue(out["ok"], goal)
            self.assertEqual(out["source"], "template")
            self.assertEqual([s["name"] for s in out["steps"]][2], "compare_items")
            self.assertIn(a, out["steps"][2]["input"], goal)
            self.assertIn(b, out["steps"][2]["input"], goal)

    def test_research_vs_goal_stays_research(self):
        # The bare "A vs B" entry sits after research on purpose: a
        # research goal that happens to contain "vs" must not become a
        # comparison of ("research X", "Y").
        out = self.dec.decompose("research Gemini vs Claude pricing")
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["steps"][-1]["name"], "write_summary")
        self.assertIn("Gemini vs Claude pricing", out["steps"][0]["input"])

    def test_one_sided_compare_falls_through_to_llm(self):
        # "compare X" names no second side — no template fits, so the LLM
        # path runs; with no LLM available that fails honestly.
        out = self.dec.decompose("compare quantum computing")
        self.assertFalse(out["ok"], out)
        self.assertIsNone(out["source"])
        self.assertIn("LLM decomposition unavailable", out["error"])

    def test_matching_is_case_insensitive(self):
        out = self.dec.decompose("RESEARCH Mars rovers")
        self.assertTrue(out["ok"], out)
        self.assertIn("Mars rovers", out["steps"][0]["input"])

    def test_empty_and_non_string_goals_fail_honestly(self):
        for bad in ("", "   ", None, 42, ["research", "x"]):
            out = self.dec.decompose(bad)
            self.assertFalse(out["ok"], bad)
            self.assertEqual(out["steps"], [])
            self.assertIn("non-empty string", out["error"])

    def test_template_stats(self):
        self.dec.decompose("research x")
        self.dec.decompose("")
        stats = self.dec.get_stats()
        self.assertEqual(stats["decompositions"], 2)
        self.assertEqual(stats["template"], 1)
        self.assertEqual(stats["failed"], 1)
        self.assertEqual(stats["llm"], 0)


class TestLlmDecomposition(unittest.TestCase):
    def _dec(self, script):
        stub = _StubOrchestrator(script)
        dec = GoalDecomposer(stub)
        return dec, stub

    def test_llm_json_parsed_and_validated(self):
        dec, stub = self._dec(
            [
                _llm_reply(
                    '[{"name": "book_flight", "input": "Delhi to Mumbai", '
                    '"capability": "context_analysis", "required": true}, '
                    '{"name": "confirm_booking", "input": "check email", "required": false}]'
                )
            ]
        )
        out = dec.decompose("plan my trip to Mumbai next week")
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["source"], "llm")
        self.assertEqual(out["confidence"], 0.6)
        self.assertEqual([s["name"] for s in out["steps"]], ["book_flight", "confirm_booking"])
        self.assertEqual(out["steps"][0]["capability"], "context_analysis")
        self.assertFalse(out["steps"][1]["required"])
        self.assertEqual(len(stub.calls), 1)
        self.assertEqual(stub.calls[0]["capability"], "context_analysis")
        self.assertTrue(stub.calls[0]["kw"]["use_llm"])
        self.assertIn("Mumbai", stub.calls[0]["text"])

    def test_llm_fenced_json_block_parsed(self):
        dec, _ = self._dec(
            [_llm_reply('Here is your plan:\n```json\n[{"name": "step_one", "input": "do it"}]\n```')]
        )
        out = dec.decompose("do something unusual for me")
        self.assertTrue(out["ok"], out)
        self.assertEqual([s["name"] for s in out["steps"]], ["step_one"])

    def test_llm_unknown_capability_defaults_to_context_analysis(self):
        dec, _ = self._dec(
            [_llm_reply('[{"name": "fly", "input": "x", "capability": "teleportation"}]')]
        )
        out = dec.decompose("do something unusual for me")
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["steps"][0]["capability"], "context_analysis")

    def test_llm_bad_json_rejected_whole(self):
        dec, _ = self._dec([_llm_reply("not json at all")])
        out = dec.decompose("do something unusual for me")
        self.assertFalse(out["ok"])
        self.assertEqual(out["steps"], [])
        self.assertIn("unusable", out["error"])

    def test_llm_duplicate_names_rejected(self):
        dec, _ = self._dec(
            [_llm_reply('[{"name": "same", "input": "a"}, {"name": "same", "input": "b"}]')]
        )
        out = dec.decompose("do something unusual for me")
        self.assertFalse(out["ok"])
        self.assertIn("duplicate", out["error"])

    def test_llm_empty_list_and_too_many_steps_rejected(self):
        for bad_text in ("[]", "[" + ",".join('{"name": "s%d", "input": "x"}' % i for i in range(9)) + "]"):
            dec, _ = self._dec([_llm_reply(bad_text)])
            out = dec.decompose("do something unusual for me")
            self.assertFalse(out["ok"], bad_text)
            self.assertEqual(out["steps"], [])

    def test_llm_unavailable_falls_back_to_honest_failure(self):
        dec, _ = self._dec([])  # stub returns the local fallback, no LLM text
        out = dec.decompose("do something unusual for me")
        self.assertFalse(out["ok"])
        self.assertEqual(out["steps"], [])
        self.assertIn("unavailable", out["error"])

    def test_llm_subtask_failure_reported(self):
        dec, _ = self._dec([{"ok": False, "error": "rate limited", "provider": "gemini"}])
        out = dec.decompose("do something unusual for me")
        self.assertFalse(out["ok"])
        self.assertIn("rate limited", out["error"])

    def test_hermes_shaped_reply_not_guessed_at(self):
        dec, _ = self._dec([{"ok": True, "provider": "hermes", "result": {"text": "[]"}}])
        out = dec.decompose("do something unusual for me")
        self.assertFalse(out["ok"])
        self.assertIn("hermes", out["error"])


class TestPlanGoal(unittest.TestCase):
    def setUp(self):
        self.planner = TaskPlanner(IntelligenceModelOrchestrator())
        self.planner.sleep_fn = lambda s: None

    def test_plan_goal_runs_template_steps_with_named_handlers(self):
        out = self.planner.plan_goal(
            "research quantum computing",
            handlers={
                "gather_sources": _handler("sources", confidence=0.9),
                "extract_facts": _handler("facts", confidence=0.8),
                "write_summary": _handler("summary", confidence=0.95),
            },
        )
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["status"], "completed")
        self.assertEqual(out["decomposition"], {"source": "template", "confidence": 0.85})
        self.assertEqual([s["name"] for s in out["steps"]], ["gather_sources", "extract_facts", "write_summary"])
        self.assertEqual(out["results"]["write_summary"]["tag"], "summary")
        self.assertEqual(out["minConfidence"], 0.8)

    def test_plan_goal_default_handler_covers_all_steps(self):
        seen = []

        def default(step_name, text):
            seen.append(step_name)
            return {"tag": step_name, "len": len(text)}

        out = self.planner.plan_goal("organize the Downloads folder", default_handler=default)
        self.assertTrue(out["ok"], out)
        self.assertEqual(seen, ["scan_target", "group_items", "apply_changes", "verify_result"])

    def test_plan_goal_missing_handler_fails_honestly_naming_the_step(self):
        out = self.planner.plan_goal(
            "research quantum computing",
            handlers={"gather_sources": _handler("sources")},
        )
        self.assertFalse(out["ok"], out)
        self.assertEqual(out["status"], "failed")
        self.assertEqual(out["error"], "no handler registered for step 'extract_facts' — pass handlers={'extract_facts': fn} or a default_handler to plan_goal")
        # The first step still ran and its result is kept, not thrown away.
        self.assertEqual(out["results"]["gather_sources"]["tag"], "sources")
        self.assertEqual(out["steps"][2]["status"], "not_run")

    def test_plan_goal_undecomposable_goal_returns_failed_report(self):
        planner = TaskPlanner(IntelligenceModelOrchestrator(), decomposer=GoalDecomposer(_StubOrchestrator()))
        planner.sleep_fn = lambda s: None
        out = planner.plan_goal("do something unusual for me", default_handler=lambda n, t: {"tag": n})
        self.assertFalse(out["ok"])
        self.assertEqual(out["status"], "failed")
        self.assertEqual(out["steps"], [])
        self.assertIn("unavailable", out["error"])
        self.assertEqual(out["decomposition"]["source"], None)
        self.assertEqual(planner.get_stats()["plans"], 0)  # nothing ran, not counted

    def test_plan_goal_rejects_non_callable_handler(self):
        with self.assertRaises(ValueError):
            self.planner.plan_goal("research x", handlers={"gather_sources": "not-a-fn"})

    def test_plan_goal_llm_steps_run_with_handlers(self):
        stub = _StubOrchestrator(
            [_llm_reply('[{"name": "book_flight", "input": "Delhi to Mumbai"}, {"name": "confirm_booking", "input": "check email"}]')]
        )
        planner = TaskPlanner(IntelligenceModelOrchestrator(), decomposer=GoalDecomposer(stub))
        planner.sleep_fn = lambda s: None
        out = planner.plan_goal(
            "plan my trip to Mumbai next week",
            handlers={"book_flight": _handler("booked"), "confirm_booking": _handler("confirmed")},
        )
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["decomposition"]["source"], "llm")
        self.assertEqual(out["results"]["confirm_booking"]["tag"], "confirmed")


class TestEngineWiring(unittest.TestCase):
    def _engine(self, tmp):
        db_path = os.path.join(tmp, "intel.db")
        store = MemoryVectorStore(db_path)
        return UserIntelligenceEngine(store, start_worker=False)

    def test_engine_decompose_and_plan_goal(self):
        with tempfile.TemporaryDirectory() as tmp:
            eng = self._engine(tmp)
            dec = eng.decompose_goal("research black holes")
            self.assertTrue(dec["ok"])
            self.assertEqual(dec["source"], "template")
            out = eng.plan_goal(
                "research black holes",
                default_handler=lambda name, text: {"tag": name, "confidence": 0.9},
            )
            self.assertTrue(out["ok"], out)
            self.assertEqual(out["decomposition"]["source"], "template")
            report = eng.get_quality_report()
            self.assertEqual(report["goalDecomposer"]["template"], 2)
            self.assertEqual(report["planner"]["plans"], 1)


if __name__ == "__main__":
    unittest.main()
