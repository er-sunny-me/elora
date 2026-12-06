"""Production step handlers for the planner (Run 26, roadmap #3 — Run 25
limitation (8): `plan_goal` had no production handler registry, so no
production caller could run a goal end to end).

Covered here, all offline (stub search/fetch, temp workspace):

- Topic/context parsing: the topic threaded into a step's input, and the
  ``[Previous step results]`` JSON block the planner appends.
- Research shape end to end through the real planner: later steps see
  earlier steps' results (threading), and the summary is built from the
  sources the first step actually found.
- Compare shape (Run 34): facts are sorted by side (word-boundary
  matching, shared when both/neither side is named) and presented as a
  side-by-side comparison; one-sided results are flagged low-confidence.
  Run 35: comparative pronouns ("the former"/"the latter") and the fact's
  source title also attribute a fact — a bare "it" still stays shared.
  Run 36: a fourth, semantic level — a fact levels 1–3 could not
  attribute is matched by local vector against each side's
  already-attributed facts, with a margin + similarity floor and a
  shared-word guard, so hash-collision similarity and ambiguous facts
  honestly stay shared.
- Unknown steps fail honestly, naming the step, with earlier results kept.
- Write shape: a real file lands under the workspace notes folder, and
  the draft is flagged low-confidence (skeleton, escalates to LLM).
- Organise shape: dry run plans moves and moves nothing; with
  ``allow_mutations=True`` the files really move; folders outside the
  workspace root are refused.
- Download shape: stub fetch writes real bytes, verified afterwards.
- Summarise shape: memories first, web fallback when the store is empty.
- Engine wiring: ``execute_goal`` + quality report carries step-handler stats.
- Backend methods: ``start_goal_plan`` / ``get_goal_plan`` run a plan on a
  thread and report it (empty goal / unknown id rejected).
"""
import json
import os
import sys
import tempfile
import threading
import time
import types
import unittest

from intelligence.orchestrator import IntelligenceModelOrchestrator
from intelligence.planner import TaskPlanner
from intelligence.step_handlers import (
    CONTEXT_MARKER,
    StepHandlerRegistry,
    _fact_side,
    _fact_side_detail,
    _prior_results,
    _profile_tokens,
    _semantic_side,
    _side_profile,
    _topic_of,
)
from memory_store import MemoryVectorStore


def setUpModule():
    # app.py pulls in audio_engine -> sounddevice, whose PortAudio lib is
    # missing on this box (same eviction pattern as test_pc_mic_wake.py).
    # The backend-method tests below never open an audio stream, so a bare
    # stub module is enough for the import to succeed.
    if "sounddevice" not in sys.modules:
        # audio_engine evaluates sd.InputStream / sd.OutputStream in
        # annotations at import time, so the stub needs those names.
        stub = types.ModuleType("sounddevice")
        stub.InputStream = type("InputStream", (), {})
        stub.OutputStream = type("OutputStream", (), {})
        sys.modules["sounddevice"] = stub
    global RosePcBackend
    from app import RosePcBackend as _Backend

    RosePcBackend = _Backend


def tearDownModule():
    sys.modules.pop("sounddevice", None)


_CANNED_QC = [
    {
        "title": "Quantum computing explained",
        "url": "https://example.com/qc1",
        "content": "Quantum computing uses qubits. Qubits can hold superposition states. This makes some problems faster to solve.",
    },
    {
        "title": "Qubits and superposition",
        "url": "https://example.com/qc2",
        "content": "Superposition lets a qubit be 0 and 1 at once. Entanglement links qubits together. Error correction remains the hard part.",
    },
    {
        "title": "Quantum hardware in 2026",
        "url": "https://example.com/qc3",
        "content": "Hardware makers now ship hundred-qubit chips. Coherence times keep improving. Commercial use is still narrow.",
    },
]


_CANNED_COMPARE = [
    {
        "title": "Gemini 4 speed",
        "url": "https://example.com/g1",
        "content": "Gemini 4 is fast and cheap. It answers in milliseconds.",
    },
    {
        "title": "Claude Opus coding",
        "url": "https://example.com/c1",
        "content": "Claude Opus writes careful code. It reviews its own output.",
    },
    {
        "title": "Both support long context",
        "url": "https://example.com/b1",
        "content": "Both Gemini 4 and Claude Opus support long context. Both models handle large files.",
    },
]


_CANNED_COMPARE_PRONOUNS = [
    {
        "title": "Gemini 4 speed",
        "url": "https://example.com/g1",
        "content": "It is fast and cheap. It answers in milliseconds.",
    },
    {
        "title": "Claude Opus coding",
        "url": "https://example.com/c1",
        "content": "The latter writes careful code. It reviews its own output.",
    },
    {
        "title": "Both support long context",
        "url": "https://example.com/b1",
        "content": "Both Gemini 4 and Claude Opus support long context. Both models handle large files.",
    },
]


# Run 36: the last three sources name neither side in their title, so
# levels 1–3 stay silent and only the semantic pass can place them —
# "It is fast and cheap." shares side A's vocabulary, "It writes
# careful code." side B's, and "It does something." shares nothing
# distinctive with either side, so it honestly stays shared.
_CANNED_COMPARE_SEMANTIC = [
    {
        "title": "Gemini 4 speed",
        "url": "https://example.com/g1",
        "content": "Gemini 4 is fast and cheap.",
    },
    {
        "title": "Claude Opus coding",
        "url": "https://example.com/c1",
        "content": "Claude Opus writes careful code.",
    },
    {
        "title": "AI benchmark notes",
        "url": "https://example.com/n1",
        "content": "It is fast and cheap.",
    },
    {
        "title": "AI benchmark notes",
        "url": "https://example.com/n2",
        "content": "It writes careful code.",
    },
    {
        "title": "AI benchmark notes",
        "url": "https://example.com/n3",
        "content": "It does something.",
    },
]


def _canned_search(results):
    def search(topic):
        return {"ok": True, "provider": "stub", "query": topic, "results": list(results), "answer": None}

    return search


def _make_registry(tmp, **kw):
    return StepHandlerRegistry(
        store=kw.pop("store", None),
        workspace_root=tmp,
        search_fn=kw.pop("search_fn", _canned_search(_CANNED_QC)),
        fetch_fn=kw.pop("fetch_fn", lambda url: b"hello-bytes"),
        **kw,
    )


def _make_planner():
    planner = TaskPlanner(IntelligenceModelOrchestrator())
    planner.sleep_fn = lambda seconds: None  # no real backoff in tests
    return planner


def _threaded_input(base, prior):
    return f"{base}\n\n{CONTEXT_MARKER}\n{json.dumps(prior)}"


class TestTopicAndContextParsing(unittest.TestCase):
    def test_topic_after_colon(self):
        self.assertEqual(_topic_of("Find reliable sources about: quantum computing"), "quantum computing")
        self.assertEqual(_topic_of("Download: https://example.com/report.pdf"), "https://example.com/report.pdf")

    def test_topic_without_colon_is_first_line(self):
        self.assertEqual(_topic_of("research quantum computing"), "research quantum computing")

    def test_topic_empty(self):
        self.assertEqual(_topic_of(""), "")
        self.assertEqual(_topic_of(None), "")

    def test_prior_results_parses_marker_json(self):
        text = _threaded_input("Extract the key facts about: X", {"gather_sources": {"sourceCount": 2}})
        self.assertEqual(_prior_results(text), {"gather_sources": {"sourceCount": 2}})

    def test_prior_results_absent_or_garbage(self):
        self.assertEqual(_prior_results("plain input, no marker"), {})
        self.assertEqual(_prior_results(f"step input\n\n{CONTEXT_MARKER}\nnot json at all"), {})
        self.assertEqual(_prior_results(None), {})


class TestResearchHandlers(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.registry = _make_registry(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_gather_sources_returns_canned(self):
        out = self.registry.default_handler("gather_sources", "Find reliable sources about: quantum computing")
        self.assertEqual(out["sourceCount"], 3)
        self.assertEqual(out["confidence"], 0.85)
        self.assertEqual(out["sources"][0]["title"], "Quantum computing explained")

    def test_gather_sources_search_failure_raises(self):
        bad = _make_registry(self.tmp.name, search_fn=lambda topic: {"ok": False, "error": "boom"})
        with self.assertRaisesRegex(RuntimeError, "web search failed"):
            bad.default_handler("gather_sources", "Find reliable sources about: quantum computing")

    def test_gather_sources_no_results_raises(self):
        empty = _make_registry(self.tmp.name, search_fn=lambda topic: {"ok": True, "results": []})
        with self.assertRaisesRegex(RuntimeError, "no sources found"):
            empty.default_handler("gather_sources", "Find reliable sources about: quantum computing")

    def test_extract_facts_uses_prior_sources(self):
        gathered = self.registry.default_handler("gather_sources", "Find reliable sources about: quantum computing")
        text = _threaded_input(
            "Extract the key facts about: quantum computing", {"gather_sources": gathered}
        )
        out = self.registry.default_handler("extract_facts", text)
        self.assertEqual(out["facts"][0]["fact"], "Quantum computing uses qubits.")
        self.assertEqual(out["factCount"], 3)

    def test_extract_facts_standalone_searches_itself(self):
        out = self.registry.default_handler("extract_facts", "Extract the key facts about: quantum computing")
        self.assertEqual(out["facts"][0]["fact"], "Quantum computing uses qubits.")

    def test_write_summary_from_prior_facts(self):
        gathered = self.registry.default_handler("gather_sources", "Find reliable sources about: quantum computing")
        facts = self.registry.default_handler(
            "extract_facts", _threaded_input("Extract the key facts about: quantum computing", {"gather_sources": gathered})
        )
        out = self.registry.default_handler(
            "write_summary",
            _threaded_input(
                "Write a short summary of: quantum computing",
                {"gather_sources": gathered, "extract_facts": facts},
            ),
        )
        self.assertIn("Quantum computing uses qubits.", out["summary"])
        self.assertEqual(out["factCount"], 3)

    def test_unknown_step_raises_naming_it(self):
        with self.assertRaisesRegex(RuntimeError, "no handler registered for step 'book_a_flight'"):
            self.registry.default_handler("book_a_flight", "Book a flight to Goa")

    def test_handlers_dict_binds_by_name(self):
        handlers = self.registry.handlers()
        self.assertEqual(set(handlers), set(self.registry._handlers))
        out = handlers["gather_sources"]("Find reliable sources about: quantum computing")
        self.assertEqual(out["sourceCount"], 3)


class TestCompareHandlers(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.registry = _make_registry(self.tmp.name, search_fn=_canned_search(_CANNED_COMPARE))

    def tearDown(self):
        self.tmp.cleanup()

    def _facts(self):
        gathered = self.registry.default_handler(
            "gather_sources", "Find reliable sources comparing: Gemini 4 vs Claude Opus"
        )
        return self.registry.default_handler(
            "extract_facts",
            _threaded_input(
                "Extract the key facts about: Gemini 4 vs Claude Opus", {"gather_sources": gathered}
            ),
        )

    def test_compare_items_sorts_facts_by_side(self):
        facts = self._facts()
        self.assertEqual(facts["factCount"], 3)
        out = self.registry.default_handler(
            "compare_items",
            _threaded_input(
                "Compare Gemini 4 with Claude Opus — sort the gathered facts by side",
                {"extract_facts": facts},
            ),
        )
        self.assertEqual(out["sideA"], "Gemini 4")
        self.assertEqual(out["sideB"], "Claude Opus")
        self.assertEqual(out["sideACount"], 1)
        self.assertEqual(out["sideBCount"], 1)
        self.assertEqual(out["sharedCount"], 1)
        self.assertEqual(out["sideAFacts"][0]["fact"], "Gemini 4 is fast and cheap.")
        self.assertEqual(out["sideBFacts"][0]["fact"], "Claude Opus writes careful code.")
        self.assertEqual(out["sharedFacts"][0]["fact"], "Both Gemini 4 and Claude Opus support long context.")
        self.assertEqual(out["confidence"], 0.7)

    def test_compare_items_standalone_gathers_itself(self):
        out = self.registry.default_handler(
            "compare_items", "Compare Gemini 4 with Claude Opus — sort the gathered facts by side"
        )
        self.assertEqual((out["sideACount"], out["sideBCount"], out["sharedCount"]), (1, 1, 1))

    def test_compare_items_one_sided_is_low_confidence(self):
        gemini_only = _make_registry(
            self.tmp.name, search_fn=_canned_search(_CANNED_COMPARE[:1])
        )
        out = gemini_only.default_handler(
            "compare_items", "Compare Gemini 4 with Claude Opus — sort the gathered facts by side"
        )
        self.assertEqual(out["sideACount"], 1)
        self.assertEqual(out["sideBCount"], 0)
        # Deliberately below the 0.55 escalation bar (same convention as
        # the skeleton draft): the plan report flags it low-confidence.
        self.assertEqual(out["confidence"], 0.5)

    def test_compare_items_unparseable_sides_raise(self):
        with self.assertRaisesRegex(RuntimeError, "could not find two sides"):
            self.registry.default_handler("compare_items", "Compare quantum computing")

    def test_present_comparison_from_prior_comparison(self):
        facts = self._facts()
        compared = self.registry.default_handler(
            "compare_items",
            _threaded_input(
                "Compare Gemini 4 with Claude Opus — sort the gathered facts by side",
                {"extract_facts": facts},
            ),
        )
        out = self.registry.default_handler(
            "present_comparison",
            _threaded_input(
                "Present the comparison of Gemini 4 with Claude Opus",
                {"extract_facts": facts, "compare_items": compared},
            ),
        )
        self.assertIn("Comparison: Gemini 4 vs Claude Opus", out["summary"])
        self.assertIn("Gemini 4 is fast and cheap.", out["summary"])
        self.assertIn("Claude Opus writes careful code.", out["summary"])
        self.assertIn("Both Gemini 4 and Claude Opus support long context.", out["summary"])
        self.assertEqual((out["sideACount"], out["sideBCount"], out["sharedCount"]), (1, 1, 1))

    def test_present_comparison_standalone(self):
        out = self.registry.default_handler(
            "present_comparison", "Present the comparison of Gemini 4 with Claude Opus"
        )
        self.assertIn("Comparison: Gemini 4 vs Claude Opus", out["summary"])
        self.assertIn("Gemini 4 is fast and cheap.", out["summary"])

    def test_fact_side_word_boundaries(self):
        # A one-letter side never matches the letter inside another word.
        self.assertEqual(_fact_side("Quantum computing uses qubits.", "A", "B"), "shared")
        # Mentions both sides -> shared; mentions neither -> shared.
        self.assertEqual(_fact_side("Gemini 4 beats Claude Opus on speed.", "Gemini 4", "Claude Opus"), "shared")
        self.assertEqual(_fact_side("Both models are fast.", "Gemini 4", "Claude Opus"), "shared")
        # A distinctive token ("Opus") is enough to name its side.
        self.assertEqual(_fact_side("Opus reviews its own output.", "Gemini 4", "Claude Opus"), "b")

    def test_fact_side_comparative_pronouns(self):
        # "the former"/"the first" name the first-named side, "the latter"/
        # "the second" the second — without naming either side.
        self.assertEqual(_fact_side("The former is fast and cheap.", "Gemini 4", "Claude Opus"), "a")
        self.assertEqual(_fact_side("The latter writes careful code.", "Gemini 4", "Claude Opus"), "b")
        self.assertEqual(_fact_side("The first one wins on speed.", "Gemini 4", "Claude Opus"), "a")
        self.assertEqual(_fact_side("The second model is safer.", "Gemini 4", "Claude Opus"), "b")
        self.assertEqual(_fact_side("THE FORMER is cheaper.", "Gemini 4", "Claude Opus"), "a")
        # Both pronouns in one fact: about both sides, stays shared.
        self.assertEqual(
            _fact_side("The former is faster than the latter.", "Gemini 4", "Claude Opus"), "shared"
        )
        # A bare "former" without "the" is not a comparison anaphor.
        self.assertEqual(
            _fact_side("A former CEO praised both tools.", "Gemini 4", "Claude Opus"), "shared"
        )
        # A bare "it" has no referent in the frame — honestly stays shared.
        self.assertEqual(_fact_side("It is fast and cheap.", "Gemini 4", "Claude Opus"), "shared")

    def test_fact_side_source_attribution(self):
        # A fact that names nothing is attributed to the side its source
        # names — the title it was extracted from.
        self.assertEqual(
            _fact_side("It is fast and cheap.", "Gemini 4", "Claude Opus", "Gemini 4 speed"), "a"
        )
        self.assertEqual(
            _fact_side("It reviews its own output.", "Gemini 4", "Claude Opus", "Claude Opus coding"), "b"
        )
        # A URL source works the same way (word boundaries around hyphens).
        self.assertEqual(
            _fact_side("It is fast.", "Gemini 4", "Claude Opus", "https://example.com/claude-opus-review"),
            "b",
        )
        # A source naming both sides, or neither, attributes nothing.
        self.assertEqual(
            _fact_side("It is fast.", "Gemini 4", "Claude Opus", "Both models compared"), "shared"
        )
        self.assertEqual(
            _fact_side("It is fast.", "Gemini 4", "Claude Opus", "AI news roundup"), "shared"
        )

    def test_fact_side_precedence(self):
        # A named side outranks a conflicting pronoun and a conflicting
        # source — the fact's own words win.
        self.assertEqual(
            _fact_side("Claude Opus is slow, the former is fast.", "Gemini 4", "Claude Opus"), "b"
        )
        self.assertEqual(
            _fact_side("Gemini 4 is fast.", "Gemini 4", "Claude Opus", "Claude Opus review"), "a"
        )
        # A pronoun outranks a conflicting source: a "former" from a
        # Claude-titled source still means side A.
        self.assertEqual(
            _fact_side("The former is faster.", "Gemini 4", "Claude Opus", "Claude Opus review"), "a"
        )

    def test_compare_items_sorts_pronoun_and_source_facts(self):
        facts = {
            "facts": [
                {"fact": "The former is fast and cheap.", "source": "Claude Opus review"},
                {"fact": "It reviews its own output.", "source": "Claude Opus coding"},
                {"fact": "It is fast and cheap.", "source": "Gemini 4 speed"},
                {"fact": "It does something.", "source": "AI news roundup"},
                {"fact": "Both support long context.", "source": "Both compared"},
            ],
            "factCount": 5,
        }
        out = self.registry.default_handler(
            "compare_items",
            _threaded_input(
                "Compare Gemini 4 with Claude Opus — sort the gathered facts by side",
                {"extract_facts": facts},
            ),
        )
        self.assertEqual((out["sideACount"], out["sideBCount"], out["sharedCount"]), (2, 1, 2))
        self.assertEqual(out["sideAFacts"][0]["fact"], "The former is fast and cheap.")
        self.assertEqual(out["sideAFacts"][1]["fact"], "It is fast and cheap.")
        self.assertEqual(out["sideBFacts"][0]["fact"], "It reviews its own output.")
        self.assertEqual(out["sharedFacts"][0]["fact"], "It does something.")
        self.assertEqual(out["sharedFacts"][1]["fact"], "Both support long context.")
        self.assertEqual(out["confidence"], 0.7)

    def test_compare_goal_pronoun_facts_end_to_end(self):
        pronoun_registry = _make_registry(
            self.tmp.name, search_fn=_canned_search(_CANNED_COMPARE_PRONOUNS)
        )
        planner = _make_planner()
        report = planner.plan_goal(
            "compare Gemini 4 with Claude Opus", default_handler=pronoun_registry.default_handler
        )
        self.assertEqual(report["status"], "completed")
        compared = report["results"]["compare_items"]
        self.assertEqual((compared["sideACount"], compared["sideBCount"], compared["sharedCount"]), (1, 1, 1))
        # "It is fast and cheap." names nothing — the "Gemini 4 speed"
        # source title puts it on side A; "The latter ..." is the pronoun.
        self.assertEqual(compared["sideAFacts"][0]["fact"], "It is fast and cheap.")
        self.assertEqual(compared["sideBFacts"][0]["fact"], "The latter writes careful code.")
        self.assertIn("It is fast and cheap.", report["results"]["present_comparison"]["summary"])

    def test_compare_goal_end_to_end(self):
        planner = _make_planner()
        report = planner.plan_goal(
            "compare Gemini 4 with Claude Opus", default_handler=self.registry.default_handler
        )
        self.assertEqual(report["status"], "completed")
        self.assertEqual(
            [s["name"] for s in report["steps"]],
            ["gather_sources", "extract_facts", "compare_items", "present_comparison"],
        )
        self.assertEqual(report["decomposition"]["source"], "template")
        compared = report["results"]["compare_items"]
        self.assertEqual((compared["sideACount"], compared["sideBCount"], compared["sharedCount"]), (1, 1, 1))
        self.assertIn("Gemini 4 is fast and cheap.", report["results"]["present_comparison"]["summary"])

    def test_compare_goal_vs_form_end_to_end(self):
        planner = _make_planner()
        report = planner.plan_goal("Gemini 4 vs Claude Opus", default_handler=self.registry.default_handler)
        self.assertEqual(report["status"], "completed")
        self.assertEqual(report["results"]["compare_items"]["sideA"], "Gemini 4")
        self.assertEqual(report["results"]["compare_items"]["sideB"], "Claude Opus")

    def test_fact_side_detail_reasons(self):
        # The reason is what decides whether the semantic pass may ever
        # look at a fact: only "unattributed" facts reach it.
        self.assertEqual(
            _fact_side_detail("Gemini 4 is fast.", "Gemini 4", "Claude Opus"), ("a", "named")
        )
        self.assertEqual(
            _fact_side_detail("Gemini 4 beats Claude Opus.", "Gemini 4", "Claude Opus"),
            ("shared", "both"),
        )
        self.assertEqual(
            _fact_side_detail("The latter is faster.", "Gemini 4", "Claude Opus"), ("b", "pronoun")
        )
        self.assertEqual(
            _fact_side_detail("The former is faster than the latter.", "Gemini 4", "Claude Opus"),
            ("shared", "both"),
        )
        self.assertEqual(
            _fact_side_detail("It is fast.", "Gemini 4", "Claude Opus", "Gemini 4 speed"),
            ("a", "source"),
        )
        self.assertEqual(
            _fact_side_detail("It is fast.", "Gemini 4", "Claude Opus", "AI news roundup"),
            ("shared", "unattributed"),
        )

    def _semantic_profiles(self):
        prof_a = _side_profile(["Gemini 4 is fast and cheap."])
        prof_b = _side_profile(["Claude Opus writes careful code."])
        tok_a = _profile_tokens(["Gemini 4 is fast and cheap."])
        tok_b = _profile_tokens(["Claude Opus writes careful code."])
        return prof_a, prof_b, tok_a, tok_b

    def test_semantic_side_units(self):
        prof_a, prof_b, tok_a, tok_b = self._semantic_profiles()
        self.assertIsNotNone(prof_a)
        self.assertIsNotNone(prof_b)
        # Shares side A's vocabulary (fast/cheap), nothing of B's.
        self.assertEqual(_semantic_side("It is fast and cheap.", prof_a, prof_b, tok_a, tok_b), "a")
        self.assertEqual(
            _semantic_side("It writes careful code.", prof_a, prof_b, tok_a, tok_b), "b"
        )
        # Shares nothing distinctive with either side.
        self.assertEqual(_semantic_side("It does something.", prof_a, prof_b, tok_a, tok_b), "shared")
        self.assertEqual(
            _semantic_side("It answers in milliseconds.", prof_a, prof_b, tok_a, tok_b), "shared"
        )
        # Vocabulary of both sides: genuinely ambiguous, stays shared
        # even though the token guard would pass for side B.
        self.assertEqual(
            _semantic_side("It is fast and writes careful code.", prof_a, prof_b, tok_a, tok_b),
            "shared",
        )
        # High cosine from hash collisions alone, no shared word: the
        # grounded-token guard holds it back (calibration: sim 0.29).
        self.assertEqual(
            _semantic_side("It costs less than the other one.", prof_a, prof_b, tok_a, tok_b),
            "shared",
        )
        # Stem-only evidence ("carefully" vs "careful") passes the
        # vector gates but not the guard — documented limit, stays shared.
        self.assertEqual(
            _semantic_side(
                "It reviews its own output carefully.", prof_a, prof_b, tok_a, tok_b
            ),
            "shared",
        )
        # No profile at all means no evidence: nothing is attributed.
        self.assertEqual(_semantic_side("It is fast and cheap.", None, None, set(), set()), "shared")
        self.assertIsNone(_side_profile([]))
        self.assertIsNone(_side_profile(["   "]))

    def test_compare_items_sorts_semantic_facts(self):
        facts = {
            "facts": [
                {"fact": "Gemini 4 is fast and cheap.", "source": "Gemini 4 speed"},
                {"fact": "Claude Opus writes careful code.", "source": "Claude Opus coding"},
                {"fact": "It is fast and cheap.", "source": "AI benchmark notes"},
                {"fact": "It writes careful code.", "source": "AI benchmark notes"},
                {"fact": "It does something.", "source": "AI benchmark notes"},
                {"fact": "Both models handle large files.", "source": "AI benchmark notes"},
                {"fact": "It is fast and writes careful code.", "source": "AI benchmark notes"},
            ],
            "factCount": 7,
        }
        out = self.registry.default_handler(
            "compare_items",
            _threaded_input(
                "Compare Gemini 4 with Claude Opus — sort the gathered facts by side",
                {"extract_facts": facts},
            ),
        )
        self.assertEqual((out["sideACount"], out["sideBCount"], out["sharedCount"]), (2, 2, 3))
        self.assertEqual(out["sideAFacts"][0]["fact"], "Gemini 4 is fast and cheap.")
        self.assertEqual(out["sideAFacts"][1]["fact"], "It is fast and cheap.")
        self.assertEqual(out["sideBFacts"][0]["fact"], "Claude Opus writes careful code.")
        self.assertEqual(out["sideBFacts"][1]["fact"], "It writes careful code.")
        self.assertEqual(out["sharedFacts"][0]["fact"], "It does something.")
        self.assertEqual(out["sharedFacts"][1]["fact"], "Both models handle large files.")
        self.assertEqual(out["sharedFacts"][2]["fact"], "It is fast and writes careful code.")
        self.assertEqual(out["confidence"], 0.7)

    def test_compare_items_semantic_needs_profile(self):
        # Every fact unattributed and no side has an attributed fact to
        # build a profile from: nothing is attributed, however close the
        # wording looks — there is no evidence to match against.
        facts = {
            "facts": [
                {"fact": "It is fast and cheap.", "source": "AI benchmark notes"},
                {"fact": "It writes careful code.", "source": "AI benchmark notes"},
            ],
            "factCount": 2,
        }
        out = self.registry.default_handler(
            "compare_items",
            _threaded_input(
                "Compare Gemini 4 with Claude Opus — sort the gathered facts by side",
                {"extract_facts": facts},
            ),
        )
        self.assertEqual((out["sideACount"], out["sideBCount"], out["sharedCount"]), (0, 0, 2))
        self.assertEqual(out["confidence"], 0.5)

    def test_compare_items_semantic_richer_profile(self):
        # The profile grows with every attributed fact: "It answers in
        # milliseconds." shares nothing with a one-fact side A, but once
        # side A also has "Gemini 4 answers in milliseconds." it lands
        # there — the semantic pass reads the whole side, not one fact.
        facts = {
            "facts": [
                {"fact": "Gemini 4 is fast and cheap.", "source": "Gemini 4 speed"},
                {"fact": "Gemini 4 answers in milliseconds.", "source": "Gemini 4 speed"},
                {"fact": "Claude Opus writes careful code.", "source": "Claude Opus coding"},
                {"fact": "Claude Opus reviews its own output.", "source": "Claude Opus coding"},
                {"fact": "It answers in milliseconds.", "source": "AI benchmark notes"},
                {"fact": "It reviews its own output.", "source": "AI benchmark notes"},
            ],
            "factCount": 6,
        }
        out = self.registry.default_handler(
            "compare_items",
            _threaded_input(
                "Compare Gemini 4 with Claude Opus — sort the gathered facts by side",
                {"extract_facts": facts},
            ),
        )
        self.assertEqual((out["sideACount"], out["sideBCount"], out["sharedCount"]), (3, 3, 0))
        self.assertEqual(out["sideAFacts"][2]["fact"], "It answers in milliseconds.")
        self.assertEqual(out["sideBFacts"][2]["fact"], "It reviews its own output.")
        self.assertEqual(out["confidence"], 0.7)

    def test_compare_goal_semantic_facts_end_to_end(self):
        semantic_registry = _make_registry(
            self.tmp.name, search_fn=_canned_search(_CANNED_COMPARE_SEMANTIC)
        )
        planner = _make_planner()
        report = planner.plan_goal(
            "compare Gemini 4 with Claude Opus", default_handler=semantic_registry.default_handler
        )
        self.assertEqual(report["status"], "completed")
        compared = report["results"]["compare_items"]
        self.assertEqual((compared["sideACount"], compared["sideBCount"], compared["sharedCount"]), (2, 2, 1))
        self.assertEqual(compared["sideAFacts"][1]["fact"], "It is fast and cheap.")
        self.assertEqual(compared["sideBFacts"][1]["fact"], "It writes careful code.")
        self.assertEqual(compared["sharedFacts"][0]["fact"], "It does something.")
        summary = report["results"]["present_comparison"]["summary"]
        self.assertIn("It is fast and cheap.", summary)
        self.assertIn("It writes careful code.", summary)


class TestContextThreading(unittest.TestCase):
    def test_research_goal_end_to_end(self):
        planner = _make_planner()
        registry = _make_registry(tempfile.mkdtemp())
        report = planner.plan_goal("research quantum computing", default_handler=registry.default_handler)
        self.assertEqual(report["status"], "completed")
        self.assertEqual([s["name"] for s in report["steps"]], ["gather_sources", "extract_facts", "write_summary"])
        # The facts came from the sources the first step found — proof the
        # planner threaded earlier results into later steps' input.
        self.assertEqual(report["results"]["extract_facts"]["facts"][0]["fact"], "Quantum computing uses qubits.")
        self.assertIn("Quantum computing uses qubits.", report["results"]["write_summary"]["summary"])
        self.assertEqual(report["decomposition"]["source"], "template")

    def test_first_step_plain_input_later_steps_see_prior_results(self):
        planner = _make_planner()
        seen = []

        def recording(step_name, text):
            seen.append((step_name, text))
            return {"confidence": 0.9, "echo": text}

        report = planner.plan_goal("research quantum computing", default_handler=recording)
        self.assertEqual(report["status"], "completed")
        self.assertNotIn(CONTEXT_MARKER, seen[0][1])
        self.assertIn(CONTEXT_MARKER, seen[1][1])
        # Step 2's input carries step 1's result (the echo of its input).
        self.assertIn("Find reliable sources about: quantum computing", seen[1][1])
        self.assertIn("gather_sources", seen[1][1])

    def test_unknown_llm_step_fails_honestly(self):
        class _StubDecomposer:
            def decompose(self, goal):
                return {
                    "ok": True,
                    "goal": goal,
                    "steps": [
                        {"name": "book_a_flight", "input": "Book a flight to Goa", "capability": "context_analysis", "required": True},
                        {"name": "confirm_booking", "input": "Confirm the booking", "capability": "context_analysis", "required": True},
                    ],
                    "source": "llm",
                    "confidence": 0.6,
                    "error": None,
                }

            def get_stats(self):
                return {}

        planner = TaskPlanner(IntelligenceModelOrchestrator(), decomposer=_StubDecomposer())
        planner.sleep_fn = lambda seconds: None
        registry = _make_registry(tempfile.mkdtemp())
        report = planner.plan_goal("book me a flight to Goa", default_handler=registry.default_handler)
        self.assertEqual(report["status"], "failed")
        self.assertIn("book_a_flight", report["error"])
        self.assertEqual(report["steps"][0]["status"], "failed")
        self.assertEqual(report["steps"][1]["status"], "not_run")


class TestWriteHandlers(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.tmp.cleanup()

    def test_write_goal_creates_real_file(self):
        planner = _make_planner()
        registry = _make_registry(self.tmp.name)
        report = planner.plan_goal("write a note about morning routines", default_handler=registry.default_handler)
        self.assertEqual(report["status"], "completed")
        saved = report["results"]["save_file"]
        self.assertTrue(saved["path"].startswith(self.tmp.name))
        self.assertTrue(os.path.isfile(saved["path"]))
        with open(saved["path"], encoding="utf-8") as fh:
            content = fh.read()
        self.assertIn("morning routines", content)
        self.assertTrue(report["results"]["verify_file"]["verified"])
        # The draft is a skeleton: low confidence, flagged by the planner.
        self.assertEqual(report["results"]["draft_content"]["confidence"], 0.5)
        self.assertIn("draft_content", report["lowConfidenceSteps"])

    def test_draft_is_a_labelled_skeleton(self):
        registry = _make_registry(self.tmp.name)
        out = registry.default_handler("draft_content", "Draft the content for: morning routines")
        self.assertEqual(out["confidence"], 0.5)
        self.assertIn("Skeleton draft", out["note"])
        self.assertIn("# morning routines", out["content"])

    def test_save_file_cannot_escape_workspace(self):
        registry = _make_registry(self.tmp.name)
        out = registry.default_handler("save_file", "Save the finished content for: ../../evil")
        self.assertTrue(os.path.commonpath([out["path"], self.tmp.name]) == self.tmp.name)
        self.assertTrue(os.path.isfile(out["path"]))

    def test_verify_file_missing_path_raises(self):
        registry = _make_registry(self.tmp.name)
        with self.assertRaisesRegex(RuntimeError, "no saved path"):
            registry.default_handler("verify_file", "Verify the saved file exists and reads back: x")


class TestOrganiseHandlers(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.inbox = os.path.join(self.tmp.name, "inbox")
        os.makedirs(self.inbox)
        for name, data in {
            "report.pdf": b"%PDF-fake",
            "photo.png": b"\x89PNG-fake",
            "notes.txt": b"hello",
            "song.mp3": b"ID3-fake",
        }.items():
            with open(os.path.join(self.inbox, name), "wb") as fh:
                fh.write(data)

    def tearDown(self):
        self.tmp.cleanup()

    def test_dry_run_plans_but_moves_nothing(self):
        planner = _make_planner()
        registry = _make_registry(self.tmp.name)
        self.assertFalse(registry.allow_mutations)
        report = planner.plan_goal("organize inbox", default_handler=registry.default_handler)
        self.assertEqual(report["status"], "completed")
        applied = report["results"]["apply_changes"]
        self.assertFalse(applied["applied"])
        self.assertEqual(len(applied["plannedMoves"]), 4)
        self.assertEqual(applied["appliedMoves"], [])
        # Nothing moved.
        self.assertEqual(sorted(os.listdir(self.inbox)), ["notes.txt", "photo.png", "report.pdf", "song.mp3"])
        self.assertTrue(report["results"]["verify_result"]["verified"])

    def test_mutations_enabled_moves_files(self):
        planner = _make_planner()
        registry = _make_registry(self.tmp.name, allow_mutations=True)
        report = planner.plan_goal("organize inbox", default_handler=registry.default_handler)
        self.assertEqual(report["status"], "completed")
        applied = report["results"]["apply_changes"]
        self.assertTrue(applied["applied"])
        self.assertEqual(len(applied["appliedMoves"]), 4)
        self.assertTrue(os.path.isfile(os.path.join(self.inbox, "documents", "report.pdf")))
        self.assertTrue(os.path.isfile(os.path.join(self.inbox, "images", "photo.png")))
        self.assertTrue(os.path.isfile(os.path.join(self.inbox, "audio", "song.mp3")))
        self.assertEqual(report["results"]["verify_result"]["checkedMoves"], 4)

    def test_group_items_by_extension(self):
        registry = _make_registry(self.tmp.name)
        scanned = registry.default_handler("scan_target", "Scan what is currently in: inbox")
        grouped = registry.default_handler(
            "group_items", _threaded_input("Decide how to group the items in: inbox", {"scan_target": scanned})
        )
        self.assertEqual(grouped["groups"]["documents"], ["notes.txt", "report.pdf"])
        self.assertEqual(grouped["groups"]["images"], ["photo.png"])
        self.assertEqual(grouped["groups"]["audio"], ["song.mp3"])

    def test_scan_rejects_outside_root(self):
        registry = _make_registry(self.tmp.name)
        with self.assertRaisesRegex(RuntimeError, "outside the workspace root"):
            registry.default_handler("scan_target", "Scan what is currently in: /etc")

    def test_scan_missing_folder_raises(self):
        registry = _make_registry(self.tmp.name)
        with self.assertRaisesRegex(RuntimeError, "folder not found"):
            registry.default_handler("scan_target", "Scan what is currently in: no_such_folder")


class TestDownloadHandlers(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.tmp.cleanup()

    def test_download_goal_end_to_end(self):
        planner = _make_planner()
        registry = _make_registry(self.tmp.name)
        report = planner.plan_goal("download https://example.com/report.pdf", default_handler=registry.default_handler)
        self.assertEqual(report["status"], "completed")
        downloaded = report["results"]["download"]
        self.assertTrue(downloaded["path"].startswith(self.tmp.name))
        self.assertEqual(downloaded["fileName"], "report.pdf")
        with open(downloaded["path"], "rb") as fh:
            self.assertEqual(fh.read(), b"hello-bytes")
        self.assertTrue(report["results"]["verify_download"]["verified"])

    def test_download_without_url_raises(self):
        registry = _make_registry(self.tmp.name)
        with self.assertRaisesRegex(RuntimeError, "no URL"):
            registry.default_handler("download", "Download: something with no url")

    def test_fetch_failure_raises(self):
        def _boom(url):
            raise RuntimeError("network down")

        registry = _make_registry(self.tmp.name, fetch_fn=_boom)
        resolved = registry.default_handler("resolve_source", "Resolve where to get it from: https://example.com/x.bin")
        with self.assertRaisesRegex(RuntimeError, "network down"):
            registry.default_handler(
                "download", _threaded_input("Download: https://example.com/x.bin", {"resolve_source": resolved})
            )


class TestSummariseHandlers(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, "mem.db")
        self.store = MemoryVectorStore(db_path=self.db_path)

    def tearDown(self):
        self.tmp.cleanup()

    def test_summarise_goal_uses_saved_memory(self):
        self.store.save_memory(
            "Quantum computing uses qubits for faster search.",
            category="fact",
            importance=4,
            use_api_embedding=False,
        )
        planner = _make_planner()
        registry = _make_registry(self.tmp.name, store=self.store)
        report = planner.plan_goal("summarise quantum computing", default_handler=registry.default_handler)
        self.assertEqual(report["status"], "completed")
        self.assertEqual(report["results"]["collect_material"]["material"][0]["kind"], "memory")
        self.assertIn("Quantum computing uses qubits", report["results"]["present_summary"]["summary"])

    def test_collect_falls_back_to_web_when_store_empty(self):
        registry = _make_registry(self.tmp.name, store=self.store)
        out = registry.default_handler("collect_material", "Collect the material to summarise: quantum computing")
        self.assertEqual(out["material"][0]["kind"], "web")
        self.assertEqual(out["materialCount"], 3)


class TestEngineWiring(unittest.TestCase):
    def test_execute_goal_and_quality_report(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = MemoryVectorStore(db_path=os.path.join(tmp, "mem.db"))
            from intelligence.engine import UserIntelligenceEngine

            eng = UserIntelligenceEngine(store, start_worker=False, workspace_root=tmp)
            eng.step_handlers.search_fn = _canned_search(_CANNED_QC)
            report = eng.execute_goal("research quantum computing")
            self.assertEqual(report["status"], "completed")
            self.assertIn("Quantum computing uses qubits.", report["results"]["write_summary"]["summary"])
            quality = eng.get_quality_report()
            self.assertGreaterEqual(quality["stepHandlers"]["handled"], 3)
            self.assertEqual(quality["stepHandlers"]["unknown"], 0)
            self.assertGreaterEqual(quality["planner"]["plans"], 1)
            eng.stop()


class TestBackendGoalPlan(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = MemoryVectorStore(db_path=os.path.join(self.tmp.name, "mem.db"))
        from intelligence.engine import UserIntelligenceEngine

        self.engine = UserIntelligenceEngine(self.store, start_worker=False, workspace_root=self.tmp.name)
        self.engine.step_handlers.search_fn = _canned_search(_CANNED_QC)
        # A bare backend instance: only the goal-plan methods are exercised,
        # so only the attributes they touch are attached.
        self.backend = object.__new__(RosePcBackend)
        self.backend.intelligence = self.engine
        self.backend._goal_plans = {}
        self.backend._goal_plans_lock = threading.Lock()
        self.broadcasts = []
        self.backend._broadcast = lambda msg: self.broadcasts.append(msg)
        self.backend._append_log = lambda *args, **kwargs: None

    def tearDown(self):
        self.engine.stop()
        self.tmp.cleanup()

    def _wait_for(self, plan_id, timeout=5.0):
        deadline = time.time() + timeout
        while time.time() < deadline:
            record = self.backend.get_goal_plan(plan_id)
            if record.get("status") != "running":
                return record
            time.sleep(0.05)
        return self.backend.get_goal_plan(plan_id)

    def test_empty_goal_rejected(self):
        self.assertFalse(self.backend.start_goal_plan("   ")["ok"])
        self.assertFalse(self.backend.start_goal_plan("")["ok"])

    def test_unknown_plan_id(self):
        res = self.backend.get_goal_plan("gp_nope")
        self.assertFalse(res["ok"])
        self.assertIn("unknown goal plan id", res["error"])

    def test_plan_runs_to_completion(self):
        started = self.backend.start_goal_plan("research quantum computing")
        self.assertTrue(started["ok"])
        plan_id = started["planId"]
        record = self._wait_for(plan_id)
        self.assertEqual(record["status"], "completed")
        self.assertIn("Quantum computing uses qubits.", record["report"]["results"]["write_summary"]["summary"])
        self.assertTrue(any(m.get("type") == "goal_plan_finished" and m.get("planId") == plan_id for m in self.broadcasts))
