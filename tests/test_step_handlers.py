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
  Run 37: a fifth level in front of it — real API embeddings
  (``gemini-embedding-001``) when the registry has an embedder, so
  synonyms ("inexpensive" for "cheap") and stems ("carefully" for
  "careful") match too; the local level stays as the fallback when the
  API is unavailable or fails, and the token guard is skipped on the
  API path because it would block exactly those wins.
  Run 38: ordinal pronouns ("the first"/"the second") only count inside
  a comparison — a comparative marker ("than", "faster", "wins", ...) must
  be in the fact, or "The first step is to install it." is a step in a
  sequence, not side A. The semantic profiles scrub the same frame words,
  so the gate cannot leak back through a profile built from a pronoun fact.
  Run 39: the pointer itself is gated on syntax — it only counts when
  followed by a verb or a side-naming noun, or as the object of a
  comparison ("The first step needs more time." and "The former CEO
  praised the tool." stay shared), and a profile needs at least two
  content words to be evidence (a one-word profile misattributes on the
  API path, measured against the real embeddings).
  Run 40: object-pointer facts get a semantic rescue — the
  comparison-object clause is scrubbed before scoring ("It is cheap,
  unlike the latter." is scored as "It is cheap."), and the object
  pointer's side is an exclusion: the fact is not about that side, so
  the other side wins on the similarity floor alone. Without the
  exclusion the "cheap" content would misattribute "It is cheap,
  unlike the former." onto side A.
  Run 41: a verb the list does not know still counts as a pointer when
  the sentence's shape proves it — the word after the pointer takes
  "the other" / a pointer as its object ("The latter outshines the
  other."), so the curated verb list no longer decides those cases.
  Run 42: up to two adverbs may sit between a comparative pointer and
  its follower ("The latter clearly outshines the other.") — they are
  skipped before the follower is read, on both sides of a parenthetical
  contrast; a third adverb still fails closed.
  Run 43: an adverb the curated list does not know still counts when
  it looks like one — the "-ly" fallback, guarded by an exclusion set
  of "-ly" nouns/adjectives/names ("family", "daily", "Kelly") and by
  the known-verb check ("rely"), so the fallback can never swallow the
  pointer's real follower.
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
import re
import sys
import tempfile
import threading
import time
import types
import unittest

from src.intelligence.orchestrator import IntelligenceModelOrchestrator
from src.intelligence.planner import TaskPlanner
from src.intelligence.step_handlers import (
    CONTEXT_MARKER,
    StepHandlerRegistry,
    _API_SEMANTIC_MARGIN,
    _API_SEMANTIC_MIN_SIM,
    _FRONTED_ACCOMPANIMENT_DENYLIST_VERBS,
    _FRONTED_ACCOMPANIMENT_NON_NOUNS,
    _FRONTED_ROLE_NOUNS,
    _FRONTED_TIME_ADVERBIALS,
    _FRONTED_TIME_HEADS,
    _FRONTED_TIME_NOUNS,
    _MIN_PROFILE_TOKENS,
    _POINTER_ADVERBS,
    _POINTER_CONTRAST_PHRASES_2,
    _POINTER_CONTRAST_PHRASES_3,
    _POINTER_DISCOURSE_MARKERS,
    _POINTER_NOUNS,
    _POINTER_PRECEDERS,
    _POINTER_VERBS,
    _fact_side,
    _fact_side_detail,
    _has_subject,
    _is_fronted_accompaniment,
    _is_fronted_accompaniment_verb,
    _is_plural_role_noun,
    _is_unknown_pointer_adverb,
    _object_pointer_side,
    _pointer_sides,
    _pointer_use_kind,
    _prior_results,
    _profile_tokens,
    _scrub_frame_words,
    _scrub_pointer_clause,
    _semantic_side,
    _side_profile,
    _skip_parenthetical_contrast,
    _skip_pointer_adverbs,
    _skip_time_adverbial,
    _topic_of,
    _word_stems,
)
from src.memory.memory_store import MemoryVectorStore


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
    from src.app import RosePcBackend as _Backend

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


# Run 37: the last three sources name neither side in their title, so
# levels 1–3 stay silent — but two of them are a synonym ("inexpensive"
# for side A's "cheap") and a stem ("carefully" for side B's "careful"),
# which only the API-embedding level can place; the local path leaves
# both shared, so this set pins the difference between the two levels.
_CANNED_COMPARE_API = [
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
        "content": "It is inexpensive.",
    },
    {
        "title": "AI benchmark notes",
        "url": "https://example.com/n2",
        "content": "It reviews its own output carefully.",
    },
    {
        "title": "AI benchmark notes",
        "url": "https://example.com/n3",
        "content": "It does something.",
    },
]


# Run 40: the last three sources name neither side in their title, so
# levels 1–3 stay silent — all three carry an object pointer
# ("unlike the latter"/"unlike the former"), which only the semantic
# pass can rescue: the clause is scrubbed before scoring, and the
# object pointer's side is an exclusion. "It is cheap, unlike the
# former." is the discriminating one — its "cheap" content points at
# side A, but the pointer says "not A", so it belongs on side B.
# Five sources on purpose: ``_extract_facts`` takes the first sentence
# of at most five sources, so a sixth would silently drop out.
_CANNED_COMPARE_OBJECT_POINTER = [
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
        "content": "It is cheap, unlike the latter.",
    },
    {
        "title": "AI benchmark notes",
        "url": "https://example.com/n2",
        "content": "It writes careful code, unlike the former.",
    },
    {
        "title": "AI benchmark notes",
        "url": "https://example.com/n3",
        "content": "It is cheap, unlike the former.",
    },
]


# Run 37: deterministic fake API embedder — 3-dim unit vectors whose
# geometry mirrors the real gemini-embedding-001 probe (high baseline
# sim ~0.58, margin separates): side A facts point at [1,0,0], side B
# at [0,1,0], and the synonym/stem facts sit close to one side without
# sharing any word with it, so only the API path (no token guard) can
# place them. Unknown texts get the neutral direction (equal sim to
# both sides, zero margin — honestly shared).
_FAKE_EMBED_VECTORS = {
    "Gemini 4 is fast and cheap.": [1.0, 0.0, 0.0],
    "Gemini 4 answers in milliseconds.": [1.0, 0.0, 0.0],
    "Claude Opus writes careful code.": [0.0, 1.0, 0.0],
    "Claude Opus reviews its own output.": [0.0, 1.0, 0.0],
    "It is inexpensive.": [0.9, 0.4358898943540673, 0.0],
    "It reviews its own output carefully.": [0.4358898943540673, 0.9, 0.0],
    "It is somewhat fast.": [0.72, 0.694, 0.0],
    "It mentions the sky.": [0.4, 0.3, 0.8660254037844386],
    "It mentions the sky": [0.4, 0.3, 0.8660254037844386],
    # Run 40: the scrubbed queries the object-pointer facts are scored
    # as — "It is cheap" leans A but stays within the real API's
    # high-baseline range of B (0.66), so only the exclusion can place
    # its "unlike the former" twin on B.
    "It is cheap": [0.75, 0.6614378277661477, 0.0],
    "it is cheap.": [0.75, 0.6614378277661477, 0.0],
    "It writes careful code": [0.4358898943540673, 0.9, 0.0],
    "It is fast": [0.9, 0.4358898943540673, 0.0],
    "It costs less": [0.4358898943540673, 0.9, 0.0],
}
_FAKE_EMBED_NEUTRAL = [0.5773502691896258, 0.5773502691896258, 0.5773502691896258]


def _fake_embed(text):
    return list(_FAKE_EMBED_VECTORS.get((text or "").strip(), _FAKE_EMBED_NEUTRAL))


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
        # A subject pointer plus an object pointer attributes to the
        # subject's side (Run 45): the object pointer only says
        # "compared against", not "about" — "The former is faster
        # than the latter." is a point for A. Only two SUBJECT
        # pointers mean the fact is about both sides (see below).
        self.assertEqual(
            _fact_side("The former is faster than the latter.", "Gemini 4", "Claude Opus"), "a"
        )
        # A bare "former" without "the" is not a comparison anaphor.
        self.assertEqual(
            _fact_side("A former CEO praised both tools.", "Gemini 4", "Claude Opus"), "shared"
        )
        # A bare "it" has no referent in the frame — honestly stays shared.
        self.assertEqual(_fact_side("It is fast and cheap.", "Gemini 4", "Claude Opus"), "shared")

    def test_fact_side_ordinal_pronouns_need_comparative_context(self):
        # Run 38: "the first"/"the second" are ordinals as well as
        # anaphors. Without a comparative marker they are steps in a
        # sequence, not a side — "The first step is to install it."
        # must not land on A.
        self.assertEqual(
            _fact_side("The first step is to install it.", "Gemini 4", "Claude Opus"), "shared"
        )
        self.assertEqual(
            _fact_side("The second step is to open the app.", "Gemini 4", "Claude Opus"),
            "shared",
        )
        # A gated-out ordinal falls through as "unattributed" (no
        # source), so the semantic pass may still rescue it on content
        # — it is NOT "both", which would lock it out of that pass.
        self.assertEqual(
            _fact_side_detail("The first step is to install it.", "Gemini 4", "Claude Opus"),
            ("shared", "unattributed"),
        )
        # With a comparative marker the same ordinal is a real anaphor.
        self.assertEqual(_fact_side("The first is faster.", "Gemini 4", "Claude Opus"), "a")
        self.assertEqual(_fact_side("The second costs less.", "Gemini 4", "Claude Opus"), "b")
        self.assertEqual(
            _fact_side("The first is cheaper than the other.", "Gemini 4", "Claude Opus"), "a"
        )
        self.assertEqual(_fact_side("THE SECOND is better.", "Gemini 4", "Claude Opus"), "b")
        self.assertEqual(
            _fact_side_detail("The first is faster.", "Gemini 4", "Claude Opus"),
            ("a", "pronoun"),
        )
        # A subject ordinal plus an object ordinal attributes to the
        # subject's side (Run 45): "the second" here is the object
        # of "than", not a second subject.
        self.assertEqual(
            _fact_side("The first is faster than the second.", "Gemini 4", "Claude Opus"),
            "a",
        )
        # Deliberate trade-off, pinned: a bare comparative-free "the
        # first" as subject ("The first writes careful code.") no
        # longer attributes by pronoun — it falls through to
        # source/semantic instead. A wrong attribution is worse than
        # shared, and the semantic pass rescues this one on content.
        self.assertEqual(
            _fact_side("The first writes careful code.", "Gemini 4", "Claude Opus"), "shared"
        )
        # "free" alone is not a comparison — no marker, no attribution.
        self.assertEqual(_fact_side("The first is free.", "Gemini 4", "Claude Opus"), "shared")
        # A gated-out ordinal still lets the source speak: the source
        # level is consulted after the pronoun level, in both directions.
        self.assertEqual(
            _fact_side(
                "The first step is to install it.", "Gemini 4", "Claude Opus", "Gemini 4 setup"
            ),
            "a",
        )
        self.assertEqual(
            _fact_side(
                "The first step is to install it.", "Gemini 4", "Claude Opus", "Claude Opus setup"
            ),
            "b",
        )
        # Run 39: "the former"/"the latter" are gated on syntax now, not
        # ungated — a verb after them is still a pointer ("The latter
        # writes careful code." -> B, "The former is free." -> A), but
        # a role noun is the adjective use, not a side.
        self.assertEqual(_fact_side("The latter writes careful code.", "Gemini 4", "Claude Opus"), "b")
        self.assertEqual(_fact_side("The former is free.", "Gemini 4", "Claude Opus"), "a")

    def test_fact_side_pointer_needs_syntactic_use(self):
        # Run 39: Run 38 limitation (9) — the gate was marker-based, not
        # syntactic. "The first step needs more time." landed on A via
        # the "more" marker, and "The former CEO praised the tool." on
        # A because "the former" was ungated. Now a pointer only counts
        # when it is USED as one: followed by a verb or a noun naming
        # the side itself, or as the object of a comparison.
        # The two headline cases from the limitation:
        self.assertEqual(
            _fact_side("The first step needs more time.", "Gemini 4", "Claude Opus"), "shared"
        )
        self.assertEqual(
            _fact_side("The former CEO praised the tool.", "Gemini 4", "Claude Opus"), "shared"
        )
        # Both stay "unattributed" (not "both"), so the semantic pass
        # may still rescue them on content — the gate locks nothing out.
        self.assertEqual(
            _fact_side_detail("The first step needs more time.", "Gemini 4", "Claude Opus"),
            ("shared", "unattributed"),
        )
        self.assertEqual(
            _fact_side_detail("The former CEO praised the tool.", "Gemini 4", "Claude Opus"),
            ("shared", "unattributed"),
        )
        # More sequence/role nouns after the pointer: none of these is
        # a side, whatever marker the sentence carries.
        self.assertEqual(
            _fact_side("The first stage is to open the app.", "Gemini 4", "Claude Opus"), "shared"
        )
        self.assertEqual(
            _fact_side("The second phase takes more time.", "Gemini 4", "Claude Opus"), "shared"
        )
        self.assertEqual(
            _fact_side("The former founder built the tool.", "Gemini 4", "Claude Opus"), "shared"
        )
        self.assertEqual(
            _fact_side("The former team shipped the update.", "Gemini 4", "Claude Opus"), "shared"
        )
        # A noun that names the side itself still counts — with a
        # comparative marker, for both pronoun kinds.
        self.assertEqual(_fact_side("The former model is faster.", "Gemini 4", "Claude Opus"), "a")
        self.assertEqual(_fact_side("The latter model costs less.", "Gemini 4", "Claude Opus"), "b")
        self.assertEqual(_fact_side("The first option is cheaper.", "Gemini 4", "Claude Opus"), "a")
        self.assertEqual(_fact_side("The second tool wins on speed.", "Gemini 4", "Claude Opus"), "b")
        # ...but a side-noun without a comparative marker is the
        # adjective use ("the former model" = the previous model), so
        # for "the former"/"the latter" it needs the marker too.
        self.assertEqual(
            _fact_side("The former model was released.", "Gemini 4", "Claude Opus"), "shared"
        )
        # Real comparatives are untouched: a verb follower plus a marker
        # still attributes, including the periphrastic ("more accurate")
        # and elliptical ("costs more") forms.
        self.assertEqual(_fact_side("The first is more accurate.", "Gemini 4", "Claude Opus"), "a")
        self.assertEqual(_fact_side("The second costs more.", "Gemini 4", "Claude Opus"), "b")
        # An object pointer alone never attributes: "It is cheap,
        # unlike the latter." is about "it", not about side B.
        self.assertEqual(
            _fact_side("It is cheap, unlike the latter.", "Gemini 4", "Claude Opus"), "shared"
        )
        self.assertEqual(
            _fact_side_detail("It is cheap, unlike the latter.", "Gemini 4", "Claude Opus"),
            ("shared", "unattributed"),
        )
        # A subject pointer plus an object pointer attributes to the
        # subject's side (Run 45) — whichever way round, and whether
        # the second one is the object of "than". Only two SUBJECT
        # pointers mean about both (see the next test method's
        # "faster and ... cheaper" case).
        self.assertEqual(
            _fact_side("The latter is cheaper than the former.", "Gemini 4", "Claude Opus"),
            "b",
        )
        self.assertEqual(
            _fact_side_detail("The latter is cheaper than the former.", "Gemini 4", "Claude Opus"),
            ("b", "pronoun"),
        )
        # A parenthetical contrast does not flip the side either: "The
        # latter, unlike the former, is faster." is about the latter
        # being faster — the object pointer ("the former") only names
        # what it is faster than. Before Run 45 both pointers fired
        # as subjects and these stayed shared.
        self.assertEqual(
            _fact_side("The latter, unlike the former, is faster.", "Gemini 4", "Claude Opus"),
            "b",
        )
        self.assertEqual(
            _fact_side("The former, unlike the latter, is faster.", "Gemini 4", "Claude Opus"),
            "a",
        )

    def test_fact_side_subject_pointer_wins_over_object_pointer(self):
        # Run 45: Run 44 limitation (10) — "The former rather than
        # the latter wins." stayed shared because the object pointer
        # misread the clause verb as its own subject. Now the kind
        # check looks backward for a preceder before reading the verb,
        # and one subject pointer attributes even when an object
        # pointer names the other side — the object only says
        # "compared against", not "about".
        # Headline cases, both directions and both contrast phrases:
        self.assertEqual(
            _fact_side("The former rather than the latter wins.", "Gemini 4", "Claude Opus"),
            "a",
        )
        self.assertEqual(
            _fact_side("The latter instead of the former wins.", "Gemini 4", "Claude Opus"),
            "b",
        )
        self.assertEqual(
            _fact_side("The latter, rather than the former, is faster.", "Gemini 4", "Claude Opus"),
            "b",
        )
        self.assertEqual(
            _fact_side("The former, instead of the latter, wins.", "Gemini 4", "Claude Opus"),
            "a",
        )
        # Same shape via "than" and via a parenthetical contrast:
        self.assertEqual(
            _fact_side("The former is faster than the latter.", "Gemini 4", "Claude Opus"), "a"
        )
        self.assertEqual(
            _fact_side("The latter is cheaper than the former.", "Gemini 4", "Claude Opus"), "b"
        )
        self.assertEqual(
            _fact_side("The latter, unlike the former, is faster.", "Gemini 4", "Claude Opus"),
            "b",
        )
        self.assertEqual(
            _fact_side("The former, compared with the latter, wins.", "Gemini 4", "Claude Opus"),
            "a",
        )
        # Two SUBJECT pointers still mean about both:
        self.assertEqual(
            _fact_side(
                "The former is faster and the latter is cheaper.", "Gemini 4", "Claude Opus"
            ),
            "shared",
        )
        self.assertEqual(
            _fact_side_detail(
                "The former is faster and the latter is cheaper.", "Gemini 4", "Claude Opus"
            ),
            ("shared", "both"),
        )
        # A fronted comparative phrase does not steal the subject —
        # the latter really wins here:
        self.assertEqual(
            _fact_side("More than the former, the latter wins.", "Gemini 4", "Claude Opus"), "b"
        )
        # An object pointer on its own still attributes nothing:
        self.assertEqual(
            _fact_side("It is cheap, unlike the latter.", "Gemini 4", "Claude Opus"), "shared"
        )
        self.assertEqual(
            _fact_side_detail("It is cheap, unlike the latter.", "Gemini 4", "Claude Opus"),
            ("shared", "unattributed"),
        )
        # Bare sentence-initial "instead" is discourse, not a
        # contrast object — the former is still the subject:
        self.assertEqual(
            _fact_side("Instead, the former wins.", "Gemini 4", "Claude Opus"), "a"
        )

    def test_fact_side_in_place_of_contrast(self):
        # Run 46: Run 45 limitation (9) — "in place of" was not a
        # contrast phrase, so "The former in place of the latter
        # wins." landed on the WRONG side (B): the latter misread
        # "wins" as its own subject, the same shape as the old
        # rather/instead bug. The kind check now looks back three
        # words for "in place of" / "in lieu of", and the first
        # pointer reads through the phrase to its verb — so the true
        # subject is recovered, both directions and both phrases:
        self.assertEqual(
            _fact_side("The former in place of the latter wins.", "Gemini 4", "Claude Opus"),
            "a",
        )
        self.assertEqual(
            _fact_side("The latter in place of the former wins.", "Gemini 4", "Claude Opus"),
            "b",
        )
        self.assertEqual(
            _fact_side("The former in lieu of the latter wins.", "Gemini 4", "Claude Opus"),
            "a",
        )
        self.assertEqual(
            _fact_side("The latter in lieu of the former wins.", "Gemini 4", "Claude Opus"),
            "b",
        )
        self.assertEqual(
            _fact_side_detail(
                "The former in place of the latter wins.", "Gemini 4", "Claude Opus"
            ),
            ("a", "pronoun"),
        )
        # Same shape via a parenthetical contrast, and with other verbs:
        self.assertEqual(
            _fact_side("The former, in place of the latter, wins.", "Gemini 4", "Claude Opus"),
            "a",
        )
        self.assertEqual(
            _fact_side("The latter, in place of the former, is faster.", "Gemini 4", "Claude Opus"),
            "b",
        )
        self.assertEqual(
            _fact_side("The former in place of the latter is faster.", "Gemini 4", "Claude Opus"),
            "a",
        )
        self.assertEqual(
            _fact_side(
                "The latter in place of the former writes careful code.",
                "Gemini 4",
                "Claude Opus",
            ),
            "b",
        )
        # Adverbs on either side of the phrase still read through:
        self.assertEqual(
            _fact_side(
                "The former clearly in place of the latter wins.", "Gemini 4", "Claude Opus"
            ),
            "a",
        )
        self.assertEqual(
            _fact_side(
                "The former in place of the latter clearly wins.", "Gemini 4", "Claude Opus"
            ),
            "a",
        )
        # Ordinals, including one whose only comparative marker is the
        # phrase itself ("runs" is a verb, not a marker — the phrase
        # has to supply the context, Run 46):
        self.assertEqual(
            _fact_side("The first in place of the second wins.", "Gemini 4", "Claude Opus"),
            "a",
        )
        self.assertEqual(
            _fact_side("The first in place of the second runs.", "Gemini 4", "Claude Opus"),
            "a",
        )
        # A fronted phrase does not steal the subject — the latter
        # really wins here, both phrases:
        self.assertEqual(
            _fact_side("In place of the former, the latter wins.", "Gemini 4", "Claude Opus"),
            "b",
        )
        self.assertEqual(
            _fact_side("In lieu of the former, the latter wins.", "Gemini 4", "Claude Opus"),
            "b",
        )
        # An object pointer on its own still attributes nothing:
        self.assertEqual(
            _fact_side("It is cheap, in place of the latter.", "Gemini 4", "Claude Opus"),
            "shared",
        )
        self.assertEqual(
            _fact_side_detail(
                "It is cheap, in place of the latter.", "Gemini 4", "Claude Opus"
            ),
            ("shared", "unattributed"),
        )
        # The marker does not leak onto sequence language: "step" is
        # no pointer follower, so the phrase alone cannot attribute.
        self.assertEqual(
            _fact_side(
                "The first step runs in place of the download.", "Gemini 4", "Claude Opus"
            ),
            "shared",
        )
        # The phrase only skips when it points at the other side —
        # "the download" is not a pointer, so nothing is read through.
        self.assertEqual(
            _fact_side(
                "The former in place of the download wins.", "Gemini 4", "Claude Opus"
            ),
            "shared",
        )

    def test_fact_side_in_preference_to_contrast(self):
        # Run 47: Run 46 limitation (9) — "in preference to" was not
        # a contrast phrase, so "The former in preference to the
        # latter wins." landed on the WRONG side (B): the latter
        # misread "wins" as its own subject, the same shape as the
        # old rather/instead bug. The probe measured it before the
        # change (side b, detail ("b", "pronoun"), kind of the former
        # ""). The phrase now joins the three-word lookback, the
        # forward parenthetical skip, the markers and the clause
        # scrub — so the true subject is recovered, both directions:
        self.assertEqual(
            _fact_side("The former in preference to the latter wins.", "Gemini 4", "Claude Opus"),
            "a",
        )
        self.assertEqual(
            _fact_side("The latter in preference to the former wins.", "Gemini 4", "Claude Opus"),
            "b",
        )
        self.assertEqual(
            _fact_side_detail(
                "The former in preference to the latter wins.", "Gemini 4", "Claude Opus"
            ),
            ("a", "pronoun"),
        )
        # Same shape via a parenthetical contrast, and with other verbs:
        self.assertEqual(
            _fact_side("The former, in preference to the latter, wins.", "Gemini 4", "Claude Opus"),
            "a",
        )
        self.assertEqual(
            _fact_side("The latter, in preference to the former, is faster.", "Gemini 4", "Claude Opus"),
            "b",
        )
        self.assertEqual(
            _fact_side("The former in preference to the latter is faster.", "Gemini 4", "Claude Opus"),
            "a",
        )
        self.assertEqual(
            _fact_side(
                "The latter in preference to the former writes careful code.",
                "Gemini 4",
                "Claude Opus",
            ),
            "b",
        )
        # Adverbs on either side of the phrase still read through:
        self.assertEqual(
            _fact_side(
                "The former clearly in preference to the latter wins.", "Gemini 4", "Claude Opus"
            ),
            "a",
        )
        self.assertEqual(
            _fact_side(
                "The former in preference to the latter clearly wins.", "Gemini 4", "Claude Opus"
            ),
            "a",
        )
        # Ordinals, including one whose only comparative marker is the
        # phrase itself ("runs" is a verb, not a marker — and
        # "preference" does not match the "prefer" marker, so the
        # phrase has to supply the context, Run 47):
        self.assertEqual(
            _fact_side("The first in preference to the second wins.", "Gemini 4", "Claude Opus"),
            "a",
        )
        self.assertEqual(
            _fact_side("The first in preference to the second runs.", "Gemini 4", "Claude Opus"),
            "a",
        )
        # A fronted phrase does not steal the subject — the latter
        # really wins here:
        self.assertEqual(
            _fact_side("In preference to the former, the latter wins.", "Gemini 4", "Claude Opus"),
            "b",
        )
        # An object pointer on its own still attributes nothing:
        self.assertEqual(
            _fact_side("It is cheap, in preference to the latter.", "Gemini 4", "Claude Opus"),
            "shared",
        )
        self.assertEqual(
            _fact_side_detail(
                "It is cheap, in preference to the latter.", "Gemini 4", "Claude Opus"
            ),
            ("shared", "unattributed"),
        )
        # The marker does not leak onto sequence language: "step" is
        # no pointer follower, so the phrase alone cannot attribute.
        self.assertEqual(
            _fact_side(
                "The first step runs in preference to the download.", "Gemini 4", "Claude Opus"
            ),
            "shared",
        )
        # The phrase only skips when it points at the other side —
        # "the download" is not a pointer, so nothing is read through.
        self.assertEqual(
            _fact_side(
                "The former in preference to the download wins.", "Gemini 4", "Claude Opus"
            ),
            "shared",
        )

    def test_fact_side_in_favour_of_contrast(self):
        # Run 48: Run 47 limitation (9) — "in favour of" / "in favor
        # of" was not a contrast phrase, so "The former in favour of
        # the latter wins." landed on the WRONG side (B): the latter
        # misread "wins" as its own subject, the same shape as the
        # old rather/instead bug. The probe measured it before the
        # change (side b, detail ("b", "pronoun"), kind of the former
        # ""). Both spellings now join the three-word lookback, the
        # forward parenthetical skip, the markers and the clause
        # scrub — so the true subject is recovered, both directions,
        # both spellings:
        self.assertEqual(
            _fact_side("The former in favour of the latter wins.", "Gemini 4", "Claude Opus"),
            "a",
        )
        self.assertEqual(
            _fact_side("The latter in favour of the former wins.", "Gemini 4", "Claude Opus"),
            "b",
        )
        self.assertEqual(
            _fact_side("The former in favor of the latter wins.", "Gemini 4", "Claude Opus"),
            "a",
        )
        self.assertEqual(
            _fact_side("The latter in favor of the former wins.", "Gemini 4", "Claude Opus"),
            "b",
        )
        self.assertEqual(
            _fact_side_detail(
                "The former in favour of the latter wins.", "Gemini 4", "Claude Opus"
            ),
            ("a", "pronoun"),
        )
        self.assertEqual(
            _fact_side_detail(
                "The latter in favor of the former wins.", "Gemini 4", "Claude Opus"
            ),
            ("b", "pronoun"),
        )
        # Same shape via a parenthetical contrast, and with other verbs:
        self.assertEqual(
            _fact_side("The former, in favour of the latter, wins.", "Gemini 4", "Claude Opus"),
            "a",
        )
        self.assertEqual(
            _fact_side("The latter, in favor of the former, is faster.", "Gemini 4", "Claude Opus"),
            "b",
        )
        self.assertEqual(
            _fact_side("The former in favor of the latter is faster.", "Gemini 4", "Claude Opus"),
            "a",
        )
        self.assertEqual(
            _fact_side(
                "The latter in favour of the former writes careful code.",
                "Gemini 4",
                "Claude Opus",
            ),
            "b",
        )
        # Adverbs on either side of the phrase still read through:
        self.assertEqual(
            _fact_side(
                "The former clearly in favor of the latter wins.", "Gemini 4", "Claude Opus"
            ),
            "a",
        )
        self.assertEqual(
            _fact_side(
                "The former in favour of the latter clearly wins.", "Gemini 4", "Claude Opus"
            ),
            "a",
        )
        # Ordinals, including one whose only comparative marker is the
        # phrase itself ("runs" is a verb, not a marker — and
        # "favour" / "favor" matches no other marker, so the phrase
        # has to supply the context, Run 48):
        self.assertEqual(
            _fact_side("The first in favour of the second wins.", "Gemini 4", "Claude Opus"),
            "a",
        )
        self.assertEqual(
            _fact_side("The first in favor of the second runs.", "Gemini 4", "Claude Opus"),
            "a",
        )
        # A fronted phrase does not steal the subject — the latter
        # really wins here, both spellings:
        self.assertEqual(
            _fact_side("In favour of the former, the latter wins.", "Gemini 4", "Claude Opus"),
            "b",
        )
        self.assertEqual(
            _fact_side("In favor of the former, the latter wins.", "Gemini 4", "Claude Opus"),
            "b",
        )
        # An object pointer on its own still attributes nothing:
        self.assertEqual(
            _fact_side("It is cheap, in favour of the latter.", "Gemini 4", "Claude Opus"),
            "shared",
        )
        self.assertEqual(
            _fact_side("It is cheap, in favor of the latter.", "Gemini 4", "Claude Opus"),
            "shared",
        )
        self.assertEqual(
            _fact_side_detail(
                "It is cheap, in favour of the latter.", "Gemini 4", "Claude Opus"
            ),
            ("shared", "unattributed"),
        )
        # The marker does not leak onto sequence language: "step" is
        # no pointer follower, so the phrase alone cannot attribute.
        self.assertEqual(
            _fact_side(
                "The first step runs in favour of the download.", "Gemini 4", "Claude Opus"
            ),
            "shared",
        )
        self.assertEqual(
            _fact_side(
                "The first step runs in favor of the download.", "Gemini 4", "Claude Opus"
            ),
            "shared",
        )
        # The phrase only skips when it points at the other side —
        # "the download" is not a pointer, so nothing is read through.
        self.assertEqual(
            _fact_side(
                "The former in favour of the download wins.", "Gemini 4", "Claude Opus"
            ),
            "shared",
        )
        self.assertEqual(
            _fact_side(
                "The former in favor of the download wins.", "Gemini 4", "Claude Opus"
            ),
            "shared",
        )

    def test_fact_side_as_opposed_to_contrast(self):
        # Run 49: Run 48 limitation (9) — "as opposed to" was a clause
        # preceder but not a three-word lookback phrase, so "The former
        # as opposed to the latter wins." stayed shared: the latter was
        # already the object (the two-word lookback catches it via
        # "opposed" in the preceders) but the former read nothing, so
        # no subject was recovered. The probe measured it before the
        # change (shared, detail ("shared", "unattributed"), kind of
        # the former ""). The phrase now joins the three-word lookback,
        # the forward parenthetical skip and the markers — so the true
        # subject is recovered, both directions:
        self.assertEqual(
            _fact_side("The former as opposed to the latter wins.", "Gemini 4", "Claude Opus"),
            "a",
        )
        self.assertEqual(
            _fact_side("The latter as opposed to the former wins.", "Gemini 4", "Claude Opus"),
            "b",
        )
        self.assertEqual(
            _fact_side_detail(
                "The former as opposed to the latter wins.", "Gemini 4", "Claude Opus"
            ),
            ("a", "pronoun"),
        )
        self.assertEqual(
            _fact_side_detail(
                "The latter as opposed to the former wins.", "Gemini 4", "Claude Opus"
            ),
            ("b", "pronoun"),
        )
        # Same shape via a parenthetical contrast, and with other verbs:
        self.assertEqual(
            _fact_side("The former, as opposed to the latter, wins.", "Gemini 4", "Claude Opus"),
            "a",
        )
        self.assertEqual(
            _fact_side("The latter, as opposed to the former, is faster.", "Gemini 4", "Claude Opus"),
            "b",
        )
        self.assertEqual(
            _fact_side("The former as opposed to the latter is faster.", "Gemini 4", "Claude Opus"),
            "a",
        )
        self.assertEqual(
            _fact_side(
                "The latter as opposed to the former writes careful code.",
                "Gemini 4",
                "Claude Opus",
            ),
            "b",
        )
        # Adverbs on either side of the phrase still read through:
        self.assertEqual(
            _fact_side(
                "The former clearly as opposed to the latter wins.", "Gemini 4", "Claude Opus"
            ),
            "a",
        )
        self.assertEqual(
            _fact_side(
                "The former as opposed to the latter clearly wins.", "Gemini 4", "Claude Opus"
            ),
            "a",
        )
        # Ordinals, including one whose only comparative marker is the
        # phrase itself ("runs" is a verb, not a marker — and
        # "opposed" matches no other marker, so the phrase has to
        # supply the context, Run 49):
        self.assertEqual(
            _fact_side("The first as opposed to the second wins.", "Gemini 4", "Claude Opus"),
            "a",
        )
        self.assertEqual(
            _fact_side("The first as opposed to the second runs.", "Gemini 4", "Claude Opus"),
            "a",
        )
        self.assertEqual(
            _fact_side("The second as opposed to the first runs.", "Gemini 4", "Claude Opus"),
            "b",
        )
        # A fronted phrase does not steal the subject — the latter
        # really wins here:
        self.assertEqual(
            _fact_side("As opposed to the former, the latter wins.", "Gemini 4", "Claude Opus"),
            "b",
        )
        self.assertEqual(
            _fact_side("As opposed to the latter, the former wins.", "Gemini 4", "Claude Opus"),
            "a",
        )
        # An object pointer on its own still attributes nothing:
        self.assertEqual(
            _fact_side("It is cheap, as opposed to the latter.", "Gemini 4", "Claude Opus"),
            "shared",
        )
        self.assertEqual(
            _fact_side_detail(
                "It is cheap, as opposed to the latter.", "Gemini 4", "Claude Opus"
            ),
            ("shared", "unattributed"),
        )
        # The marker does not leak onto sequence language: "step" is
        # no pointer follower, so the phrase alone cannot attribute.
        self.assertEqual(
            _fact_side(
                "The first step runs as opposed to the download.", "Gemini 4", "Claude Opus"
            ),
            "shared",
        )
        # The phrase only skips when it points at the other side —
        # "the download" is not a pointer, so nothing is read
        # through. Run 64: "the other" DOES point at the other side
        # — the parenthetical contrast names it either way, so the
        # phrase is skipped the same as for a pointer word (the
        # Run 57 parenthetical skip already counted "the other" as
        # the pointer) and the former reads "wins".
        self.assertEqual(
            _fact_side(
                "The former as opposed to the download wins.", "Gemini 4", "Claude Opus"
            ),
            "shared",
        )
        self.assertEqual(
            _fact_side(
                "The former as opposed to the other wins.", "Gemini 4", "Claude Opus"
            ),
            "a",
        )
        # A bare phrase with no verb after it fails closed.
        self.assertEqual(
            _fact_side("The former as opposed to the latter.", "Gemini 4", "Claude Opus"),
            "shared",
        )
        # "opposed" as a genuine verb is not stolen by the skip:
        # "The former opposed the latter." still lands on A via the
        # Run 41 shape rule ("opposed" followed by "the latter").
        self.assertEqual(
            _fact_side("The former opposed the latter.", "Gemini 4", "Claude Opus"),
            "a",
        )

    def test_fact_side_in_contrast_to_contrast(self):
        # Run 50: Run 49 limitation (9) — "in contrast to" was a
        # clause preceder and a marker but not a three-word lookback
        # phrase, so "The former in contrast to the latter wins."
        # stayed shared: the latter was already the object (the
        # two-word lookback catches it via "contrast" in the
        # preceders) but the former read nothing, so no subject was
        # recovered. The probe measured it before the change (shared,
        # detail ("shared", "unattributed"), kind of the former "").
        # The phrase now joins the three-word lookback and the
        # forward parenthetical skip — and nothing else, because
        # "contrast" is already a marker and the clause scrub already
        # writes the phrase out in full — so the true subject is
        # recovered, both directions:
        self.assertEqual(
            _fact_side("The former in contrast to the latter wins.", "Gemini 4", "Claude Opus"),
            "a",
        )
        self.assertEqual(
            _fact_side("The latter in contrast to the former wins.", "Gemini 4", "Claude Opus"),
            "b",
        )
        self.assertEqual(
            _fact_side_detail(
                "The former in contrast to the latter wins.", "Gemini 4", "Claude Opus"
            ),
            ("a", "pronoun"),
        )
        self.assertEqual(
            _fact_side_detail(
                "The latter in contrast to the former wins.", "Gemini 4", "Claude Opus"
            ),
            ("b", "pronoun"),
        )
        # Same shape via a parenthetical contrast, and with other verbs:
        self.assertEqual(
            _fact_side("The former, in contrast to the latter, wins.", "Gemini 4", "Claude Opus"),
            "a",
        )
        self.assertEqual(
            _fact_side("The latter, in contrast to the former, is faster.", "Gemini 4", "Claude Opus"),
            "b",
        )
        self.assertEqual(
            _fact_side("The former in contrast to the latter is faster.", "Gemini 4", "Claude Opus"),
            "a",
        )
        self.assertEqual(
            _fact_side(
                "The latter in contrast to the former writes careful code.",
                "Gemini 4",
                "Claude Opus",
            ),
            "b",
        )
        # Adverbs on either side of the phrase still read through:
        self.assertEqual(
            _fact_side(
                "The former clearly in contrast to the latter wins.", "Gemini 4", "Claude Opus"
            ),
            "a",
        )
        self.assertEqual(
            _fact_side(
                "The former in contrast to the latter clearly wins.", "Gemini 4", "Claude Opus"
            ),
            "a",
        )
        # Ordinals, including one whose only comparative marker is
        # the phrase itself — which needs no new marker entry here,
        # because "contrast" already is one ("runs" is a verb, not a
        # marker, so the phrase has to supply the context, Run 50):
        self.assertEqual(
            _fact_side("The first in contrast to the second wins.", "Gemini 4", "Claude Opus"),
            "a",
        )
        self.assertEqual(
            _fact_side("The first in contrast to the second runs.", "Gemini 4", "Claude Opus"),
            "a",
        )
        self.assertEqual(
            _fact_side("The second in contrast to the first runs.", "Gemini 4", "Claude Opus"),
            "b",
        )
        # A fronted phrase does not steal the subject — the latter
        # really wins here:
        self.assertEqual(
            _fact_side("In contrast to the former, the latter wins.", "Gemini 4", "Claude Opus"),
            "b",
        )
        self.assertEqual(
            _fact_side("In contrast to the latter, the former wins.", "Gemini 4", "Claude Opus"),
            "a",
        )
        # An object pointer on its own still attributes nothing:
        self.assertEqual(
            _fact_side("It is cheap, in contrast to the latter.", "Gemini 4", "Claude Opus"),
            "shared",
        )
        self.assertEqual(
            _fact_side_detail(
                "It is cheap, in contrast to the latter.", "Gemini 4", "Claude Opus"
            ),
            ("shared", "unattributed"),
        )
        # The marker does not leak onto sequence language: "step" is
        # no pointer follower, so the phrase alone cannot attribute.
        self.assertEqual(
            _fact_side(
                "The first step runs in contrast to the download.", "Gemini 4", "Claude Opus"
            ),
            "shared",
        )
        # The phrase only skips when it points at the other side —
        # "the download" is not a pointer, so nothing is read
        # through. Run 64: "the other" DOES point at the other side
        # (see the "as opposed to" pins above), so the former reads
        # "wins" through it.
        self.assertEqual(
            _fact_side(
                "The former in contrast to the download wins.", "Gemini 4", "Claude Opus"
            ),
            "shared",
        )
        self.assertEqual(
            _fact_side(
                "The former in contrast to the other wins.", "Gemini 4", "Claude Opus"
            ),
            "a",
        )
        # A bare phrase with no verb after it fails closed.
        self.assertEqual(
            _fact_side("The former in contrast to the latter.", "Gemini 4", "Claude Opus"),
            "shared",
        )

    def test_fact_side_in_comparison_to_with_contrast(self):
        # Run 51: Run 50 limitation (9) — "in comparison to" /
        # "in comparison with" were not a three-word lookback phrase
        # at all, so "The former in comparison to the latter wins."
        # landed on the WRONG side (B): the latter was not even the
        # object ("comparison" is no preceder — "compared" is, so the
        # two-word lookback never caught it), it misread "wins" as
        # its own subject, and the former read nothing. The probe
        # measured it before the change (side B, detail ("b",
        # "pronoun"), kind of the former "", kind of the latter
        # "verb"). Both phrases now join the three-word lookback and
        # the forward parenthetical skip — and the clause scrub too,
        # which the earlier phrases already had: the scrub did not
        # write "in comparison to/with" out, so "It is cheap, in
        # comparison to the latter." was neither scrubbed nor an
        # object-pointer exclusion. No marker entry is needed:
        # "comparison" already is one. The true subject is now
        # recovered, both directions, both prepositions:
        for phrase in ("in comparison to", "in comparison with"):
            self.assertEqual(
                _fact_side(
                    f"The former {phrase} the latter wins.", "Gemini 4", "Claude Opus"
                ),
                "a",
            )
            self.assertEqual(
                _fact_side(
                    f"The latter {phrase} the former wins.", "Gemini 4", "Claude Opus"
                ),
                "b",
            )
            self.assertEqual(
                _fact_side_detail(
                    f"The former {phrase} the latter wins.", "Gemini 4", "Claude Opus"
                ),
                ("a", "pronoun"),
            )
            self.assertEqual(
                _fact_side_detail(
                    f"The latter {phrase} the former wins.", "Gemini 4", "Claude Opus"
                ),
                ("b", "pronoun"),
            )
        # Same shape via a parenthetical contrast, and with other verbs:
        self.assertEqual(
            _fact_side(
                "The former, in comparison to the latter, wins.", "Gemini 4", "Claude Opus"
            ),
            "a",
        )
        self.assertEqual(
            _fact_side(
                "The latter, in comparison with the former, is faster.",
                "Gemini 4",
                "Claude Opus",
            ),
            "b",
        )
        self.assertEqual(
            _fact_side(
                "The former in comparison with the latter is faster.",
                "Gemini 4",
                "Claude Opus",
            ),
            "a",
        )
        self.assertEqual(
            _fact_side(
                "The latter in comparison to the former writes careful code.",
                "Gemini 4",
                "Claude Opus",
            ),
            "b",
        )
        # Adverbs on either side of the phrase still read through:
        self.assertEqual(
            _fact_side(
                "The former clearly in comparison to the latter wins.",
                "Gemini 4",
                "Claude Opus",
            ),
            "a",
        )
        self.assertEqual(
            _fact_side(
                "The former in comparison with the latter clearly wins.",
                "Gemini 4",
                "Claude Opus",
            ),
            "a",
        )
        # Ordinals, including one whose only comparative marker is
        # the phrase itself — which needs no new marker entry here,
        # because "comparison" already is one ("runs" is a verb, not
        # a marker, so the phrase has to supply the context, Run 51):
        self.assertEqual(
            _fact_side(
                "The first in comparison to the second wins.", "Gemini 4", "Claude Opus"
            ),
            "a",
        )
        self.assertEqual(
            _fact_side(
                "The first in comparison with the second runs.", "Gemini 4", "Claude Opus"
            ),
            "a",
        )
        self.assertEqual(
            _fact_side(
                "The second in comparison to the first runs.", "Gemini 4", "Claude Opus"
            ),
            "b",
        )
        # A fronted phrase does not steal the subject — the latter
        # really wins here:
        self.assertEqual(
            _fact_side(
                "In comparison to the former, the latter wins.", "Gemini 4", "Claude Opus"
            ),
            "b",
        )
        self.assertEqual(
            _fact_side(
                "In comparison with the latter, the former wins.", "Gemini 4", "Claude Opus"
            ),
            "a",
        )
        # An object pointer on its own still attributes nothing:
        self.assertEqual(
            _fact_side(
                "It is cheap, in comparison to the latter.", "Gemini 4", "Claude Opus"
            ),
            "shared",
        )
        self.assertEqual(
            _fact_side_detail(
                "It is cheap, in comparison with the latter.", "Gemini 4", "Claude Opus"
            ),
            ("shared", "unattributed"),
        )
        # The marker does not leak onto sequence language: "step" is
        # no pointer follower, so the phrase alone cannot attribute.
        self.assertEqual(
            _fact_side(
                "The first step runs in comparison to the download.",
                "Gemini 4",
                "Claude Opus",
            ),
            "shared",
        )
        # The phrase only skips when it points at the other side —
        # "the download" is not a pointer, so nothing is read
        # through. Run 64: "the other" DOES point at the other side
        # (see the "as opposed to" pins above), so the former reads
        # "wins" through it.
        self.assertEqual(
            _fact_side(
                "The former in comparison to the download wins.", "Gemini 4", "Claude Opus"
            ),
            "shared",
        )
        self.assertEqual(
            _fact_side(
                "The former in comparison with the other wins.", "Gemini 4", "Claude Opus"
            ),
            "a",
        )
        # A bare phrase with no verb after it fails closed.
        self.assertEqual(
            _fact_side(
                "The former in comparison to the latter.", "Gemini 4", "Claude Opus"
            ),
            "shared",
        )
        # "compared" as a genuine verb is not stolen by the phrase:
        # the Run 41 shape rule still reads it.
        self.assertEqual(
            _fact_side("The former compared the latter.", "Gemini 4", "Claude Opus"),
            "a",
        )

    def test_fact_side_contrasts_with_prepositional_object(self):
        # Run 52: Run 51 limitation (9) — "The former contrasts with
        # the latter." stayed shared: "contrasts" is no verb the gate
        # reads, and the Run 41 shape rule needed the object right
        # after the verb, with "with" sitting between. The probe
        # measured it before the change (shared, "unattributed") —
        # and the trailing-verb variant landed on the WRONG side
        # (B): the latter misread "wins" as its own subject. The
        # shape rule now allows one preposition between verb and
        # object, and the backward read makes a pointer after [word,
        # preposition] the object — so both variants land on the
        # true subject, both directions, all four prepositions:
        for verb, prep in (
            ("contrasts", "with"),
            ("differs", "from"),
            ("clashes", "with"),
            ("competes", "against"),
            ("contrasts", "to"),
            ("varies", "from"),
            ("deviates", "from"),
            ("diverges", "from"),
        ):
            self.assertEqual(
                _fact_side(
                    f"The former {verb} {prep} the latter.", "Gemini 4", "Claude Opus"
                ),
                "a",
            )
            self.assertEqual(
                _fact_side(
                    f"The latter {verb} {prep} the former.", "Gemini 4", "Claude Opus"
                ),
                "b",
            )
            self.assertEqual(
                _fact_side_detail(
                    f"The former {verb} {prep} the latter.", "Gemini 4", "Claude Opus"
                ),
                ("a", "pronoun"),
            )
            self.assertEqual(
                _fact_side_detail(
                    f"The latter {verb} {prep} the former.", "Gemini 4", "Claude Opus"
                ),
                ("b", "pronoun"),
            )
            # The trailing-verb variant needs the backward half too:
            # without it the latter reads "wins" as its own subject
            # and the fact goes shared-"both" instead of the subject.
            self.assertEqual(
                _fact_side(
                    f"The former {verb} {prep} the latter wins.",
                    "Gemini 4",
                    "Claude Opus",
                ),
                "a",
            )
            self.assertEqual(
                _fact_side(
                    f"The latter {verb} {prep} the former wins.",
                    "Gemini 4",
                    "Claude Opus",
                ),
                "b",
            )
        # The same shape via a parenthetical contrast, and with
        # other verbs — and with "the other"/"the others" as the
        # object instead of a pointer:
        self.assertEqual(
            _fact_side(
                "The former, contrasting with the latter, wins.", "Gemini 4", "Claude Opus"
            ),
            "a",
        )
        self.assertEqual(
            _fact_side(
                "The latter, differing from the former, is faster.", "Gemini 4", "Claude Opus"
            ),
            "b",
        )
        self.assertEqual(
            _fact_side("The former contrasts with the others.", "Gemini 4", "Claude Opus"),
            "a",
        )
        self.assertEqual(
            _fact_side("The former differs from the other.", "Gemini 4", "Claude Opus"),
            "a",
        )
        # Adverbs between verb and preposition still read through
        # (up to two), and so do adverbs before the verb:
        self.assertEqual(
            _fact_side(
                "The former contrasts clearly with the latter.", "Gemini 4", "Claude Opus"
            ),
            "a",
        )
        self.assertEqual(
            _fact_side(
                "The former differs greatly from the latter.", "Gemini 4", "Claude Opus"
            ),
            "a",
        )
        self.assertEqual(
            _fact_side(
                "The former clearly contrasts with the latter.", "Gemini 4", "Claude Opus"
            ),
            "a",
        )
        # Ordinals, including ones whose only comparative marker is
        # the verb itself ("runs" is a verb, not a marker, so the
        # verb has to supply the context — the new marker entries):
        for verb, prep in (
            ("contrasts", "with"),
            ("differs", "from"),
            ("clashes", "with"),
            ("competes", "against"),
            ("varies", "from"),
            ("deviates", "from"),
            ("diverges", "from"),
        ):
            self.assertEqual(
                _fact_side(
                    f"The first {verb} {prep} the second runs.", "Gemini 4", "Claude Opus"
                ),
                "a",
            )
            self.assertEqual(
                _fact_side(
                    f"The second {verb} {prep} the first runs.", "Gemini 4", "Claude Opus"
                ),
                "b",
            )
        # "in contrast with" — the "with" sibling Run 50 never
        # added — joins the three-word family: lookback, forward
        # skip and clause scrub. Both directions, and the ordinal
        # whose only marker is the phrase itself:
        self.assertEqual(
            _fact_side(
                "The former in contrast with the latter wins.", "Gemini 4", "Claude Opus"
            ),
            "a",
        )
        self.assertEqual(
            _fact_side(
                "The latter in contrast with the former wins.", "Gemini 4", "Claude Opus"
            ),
            "b",
        )
        self.assertEqual(
            _fact_side(
                "The first in contrast with the second runs.", "Gemini 4", "Claude Opus"
            ),
            "a",
        )
        self.assertEqual(
            _fact_side(
                "The second in contrast with the first runs.", "Gemini 4", "Claude Opus"
            ),
            "b",
        )
        # A fronted phrase does not steal the subject — the latter
        # really wins here:
        self.assertEqual(
            _fact_side(
                "In contrast with the former, the latter wins.", "Gemini 4", "Claude Opus"
            ),
            "b",
        )
        self.assertEqual(
            _fact_side(
                "In contrast with the latter, the former wins.", "Gemini 4", "Claude Opus"
            ),
            "a",
        )
        # A fronted dative still reads its verb — the backward rule
        # needs two words before the pointer:
        self.assertEqual(
            _fact_side("To the latter belongs the prize.", "Gemini 4", "Claude Opus"), "b"
        )
        # An object pointer on its own still attributes nothing:
        self.assertEqual(
            _fact_side(
                "It is cheap, in contrast with the latter.", "Gemini 4", "Claude Opus"
            ),
            "shared",
        )
        self.assertEqual(
            _fact_side_detail(
                "It is cheap, in contrast with the latter.", "Gemini 4", "Claude Opus"
            ),
            ("shared", "unattributed"),
        )
        # The backward read also repairs a pre-existing wrong-side
        # case: "close" is a listed verb, so "It is cheap, with the
        # latter close behind." used to land on B (probe-measured);
        # the object reading wins now and it stays shared.
        self.assertEqual(
            _fact_side(
                "It is cheap, with the latter close behind.", "Gemini 4", "Claude Opus"
            ),
            "shared",
        )
        # The same backward read fixes the parenthetical "with" pair
        # that used to go shared-"both" (both pointers read "wins"):
        self.assertEqual(
            _fact_side(
                "The former, with the latter, wins.", "Gemini 4", "Claude Opus"
            ),
            "a",
        )
        self.assertEqual(
            _fact_side(
                "The latter, with the former, wins.", "Gemini 4", "Claude Opus"
            ),
            "b",
        )
        # The marker does not leak onto sequence language: "step" is
        # no pointer follower, so the phrase alone cannot attribute.
        self.assertEqual(
            _fact_side(
                "The first step runs in contrast with the download.",
                "Gemini 4",
                "Claude Opus",
            ),
            "shared",
        )
        # The shape only fires when it points at the other side —
        # "the download" is not a pointer, and neither is a bare
        # verb with no object at all, so nothing is read through.
        self.assertEqual(
            _fact_side(
                "The former contrasts with the download wins.", "Gemini 4", "Claude Opus"
            ),
            "shared",
        )
        self.assertEqual(
            _fact_side(
                "The former in contrast with the download wins.", "Gemini 4", "Claude Opus"
            ),
            "shared",
        )
        self.assertEqual(
            _fact_side("The former contrasts sharply.", "Gemini 4", "Claude Opus"),
            "shared",
        )
        # "contrast" as a noun is deliberately NOT a verb: a verb
        # entry here would newly misattribute these to A.
        self.assertEqual(
            _fact_side(
                "The former contrast between the two is stark.", "Gemini 4", "Claude Opus"
            ),
            "shared",
        )
        self.assertEqual(
            _fact_side("The former contrast was stark.", "Gemini 4", "Claude Opus"),
            "shared",
        )
        # The trade-off, pinned: any unknown verb in the shape
        # counts, so "lives with" / "eats with" / "listens to" read
        # the same way "hugs the latter" already did through the
        # direct-object shape (Run 41) — accepted, not a leak.
        self.assertEqual(
            _fact_side("The former lives with the latter.", "Gemini 4", "Claude Opus"),
            "a",
        )
        self.assertEqual(
            _fact_side("The former eats with the latter.", "Gemini 4", "Claude Opus"),
            "a",
        )
        self.assertEqual(
            _fact_side("The former listens to the latter.", "Gemini 4", "Claude Opus"),
            "a",
        )
        # The leak controls still hold: a role noun / step in the
        # follower slot never reaches the shape rule.
        self.assertEqual(
            _fact_side(
                "The former CEO praised with the latter.", "Gemini 4", "Claude Opus"
            ),
            "shared",
        )
        self.assertEqual(
            _fact_side(
                "The first step runs with the latter.", "Gemini 4", "Claude Opus"
            ),
            "shared",
        )
        # "compared" as a genuine verb is not stolen by the new
        # shape: the Run 41 rule still reads it.
        self.assertEqual(
            _fact_side("The former compared the latter.", "Gemini 4", "Claude Opus"),
            "a",
        )

    def test_fact_side_fronted_dative_leading_word(self):
        # Run 53: Run 52 limitation (9) — an inverted fronted
        # dative with a leading word went shared: "And to the latter
        # belongs the prize." The Run 52 backward rule read the
        # latter as the object of "to", so no subject was recovered.
        # A verb phrase cannot end in a conjunction or discourse
        # adverb, so [leader, "to", pointer] heads a new clause —
        # the pointer is the fronted dative and reads its verb.
        # The probe measured all of these shared before the change
        # (/tmp/probe_run53_dative.py).
        for leader in (
            "And",
            "But",
            "So",
            "Then",
            "Also",
            "Yet",
            "However,",
            "Still,",
            "Now",
            "Well,",
            "Even",
            "Just",
            "Only",
        ):
            self.assertEqual(
                _fact_side(
                    f"{leader} to the latter belongs the prize.",
                    "Gemini 4",
                    "Claude Opus",
                ),
                "b",
            )
            self.assertEqual(
                _fact_side(
                    f"{leader} to the former belongs the prize.",
                    "Gemini 4",
                    "Claude Opus",
                ),
                "a",
            )
        # Two leading words stack the same way:
        self.assertEqual(
            _fact_side(
                "And so to the latter belongs the prize.", "Gemini 4", "Claude Opus"
            ),
            "b",
        )
        self.assertEqual(
            _fact_side_detail(
                "And to the latter belongs the prize.", "Gemini 4", "Claude Opus"
            ),
            ("b", "pronoun"),
        )
        self.assertEqual(
            _fact_side_detail(
                "But to the former belongs the prize.", "Gemini 4", "Claude Opus"
            ),
            ("a", "pronoun"),
        )
        # Ordinals, including ones whose only comparative marker is
        # the verb itself — "belong" joins the markers this run, so
        # the bare ordinal (shared before, for want of context
        # alone) lands too:
        self.assertEqual(
            _fact_side(
                "And to the second belongs the prize.", "Gemini 4", "Claude Opus"
            ),
            "b",
        )
        self.assertEqual(
            _fact_side(
                "And to the first belongs the prize.", "Gemini 4", "Claude Opus"
            ),
            "a",
        )
        self.assertEqual(
            _fact_side(
                "To the second belongs the prize.", "Gemini 4", "Claude Opus"
            ),
            "b",
        )
        self.assertEqual(
            _fact_side(
                "To the first belongs the prize.", "Gemini 4", "Claude Opus"
            ),
            "a",
        )
        # The marker does not leak onto sequence language: "step"
        # is no pointer follower, so "belongs" alone cannot
        # attribute.
        self.assertEqual(
            _fact_side(
                "The first step belongs to the setup.", "Gemini 4", "Claude Opus"
            ),
            "shared",
        )
        self.assertEqual(
            _fact_side(
                "The first belongs to the download.", "Gemini 4", "Claude Opus"
            ),
            "a",
        )
        # A two-clause fact now reads both its subjects, so it goes
        # shared-"both" — the honest reading for two claims about
        # two sides (was A, by misreading the latter as an object).
        self.assertEqual(
            _fact_side(
                "The former wins, and to the latter belongs the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "shared",
        )
        self.assertEqual(
            _fact_side_detail(
                "The former wins, and to the latter belongs the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            ("shared", "both"),
        )
        # Two fronted datives are two subjects — shared as well,
        # same outcome as before, now for the right reason:
        self.assertEqual(
            _fact_side(
                "And to the latter belongs the prize, and to the former belongs the crown.",
                "Gemini 4",
                "Claude Opus",
            ),
            "shared",
        )
        self.assertEqual(
            _fact_side_detail(
                "And to the latter belongs the prize, and to the former belongs the crown.",
                "Gemini 4",
                "Claude Opus",
            ),
            ("shared", "both"),
        )
        # An unattributed first clause does not stop the dative:
        # the only subject pointer is the latter.
        self.assertEqual(
            _fact_side(
                "It is cheap, and to the latter belongs the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "b",
        )
        # The guard never fires on a genuine object — "to" there
        # belongs to a verb phrase ("gives ... to", "belongs to"),
        # and the word before it is no leader:
        self.assertEqual(
            _fact_side(
                "The former gives the prize to the latter.", "Gemini 4", "Claude Opus"
            ),
            "a",
        )
        self.assertEqual(
            _fact_side(
                "The latter belongs to the former.", "Gemini 4", "Claude Opus"
            ),
            "b",
        )
        self.assertEqual(
            _fact_side(
                "And the latter belongs to the former.", "Gemini 4", "Claude Opus"
            ),
            "b",
        )
        # The Run 52 repairs still hold — the guard is scoped to
        # "to", so a parenthetical "with" phrase is untouched:
        self.assertEqual(
            _fact_side(
                "It is cheap, with the latter close behind.", "Gemini 4", "Claude Opus"
            ),
            "shared",
        )
        self.assertEqual(
            _fact_side(
                "The former, with the latter, wins.", "Gemini 4", "Claude Opus"
            ),
            "a",
        )
        # Run 54: the two out-of-scope pins above are now fixed in
        # their own run — a fronted "with" phrase with a leading
        # word, and a prepositional lead-in before a dative, both
        # land on their side now (deliberate semantic change, not a
        # weakening — see test_fact_side_fronted_with_accompaniment
        # and test_fact_side_fronted_dative_comma_lead_in).
        self.assertEqual(
            _fact_side(
                "And with the latter comes the prize.", "Gemini 4", "Claude Opus"
            ),
            "b",
        )
        self.assertEqual(
            _fact_side(
                "In the end, to the latter belongs the prize.", "Gemini 4", "Claude Opus"
            ),
            "b",
        )
        # A bare dative fragment with no verb still fails closed:
        self.assertEqual(
            _fact_side(
                "And to the latter, the prize.", "Gemini 4", "Claude Opus"
            ),
            "shared",
        )

    def test_fact_side_fronted_with_accompaniment(self):
        # Run 54: Run 53 limitation (9) — a fronted "with" phrase
        # with a leading word went shared: "And with the latter
        # comes the prize." The Run 52 backward rule read the
        # latter as the object of "with", so no subject was
        # recovered. Two halves, both needed: a leader word before
        # "with" says the phrase starts a new clause, and the
        # follower after the pointer says whether it is a fronted
        # accompaniment ("comes the prize" — a whole clause about
        # the pointer) or a parenthetical ("close behind" — the
        # Run 52 repair). The probe measured all of these shared
        # before the change (/tmp/probe_run54_with.py).
        for leader in (
            "And",
            "But",
            "So",
            "Then",
            "Also",
            "Yet",
            "However,",
            "Still,",
            "Now",
            "Well,",
            "Even",
            "Just",
            "Only",
        ):
            self.assertEqual(
                _fact_side(
                    f"{leader} with the latter comes the prize.",
                    "Gemini 4",
                    "Claude Opus",
                ),
                "b",
            )
            self.assertEqual(
                _fact_side(
                    f"{leader} with the former comes the prize.",
                    "Gemini 4",
                    "Claude Opus",
                ),
                "a",
            )
        # Two leading words stack the same way:
        self.assertEqual(
            _fact_side(
                "And so with the latter comes the prize.", "Gemini 4", "Claude Opus"
            ),
            "b",
        )
        self.assertEqual(
            _fact_side_detail(
                "And with the latter comes the prize.", "Gemini 4", "Claude Opus"
            ),
            ("b", "pronoun"),
        )
        self.assertEqual(
            _fact_side_detail(
                "But with the former comes the prize.", "Gemini 4", "Claude Opus"
            ),
            ("a", "pronoun"),
        )
        # Other inversion verbs, and the indefinite articles:
        self.assertEqual(
            _fact_side(
                "And with the latter arrives the package.", "Gemini 4", "Claude Opus"
            ),
            "b",
        )
        self.assertEqual(
            _fact_side(
                "And with the latter came the prize.", "Gemini 4", "Claude Opus"
            ),
            "b",
        )
        self.assertEqual(
            _fact_side(
                "And with the latter goes the trophy.", "Gemini 4", "Claude Opus"
            ),
            "b",
        )
        self.assertEqual(
            _fact_side(
                "And with the latter follows the prize.", "Gemini 4", "Claude Opus"
            ),
            "b",
        )
        self.assertEqual(
            _fact_side(
                "And with the latter comes a prize.", "Gemini 4", "Claude Opus"
            ),
            "b",
        )
        self.assertEqual(
            _fact_side(
                "And with the latter comes an award.", "Gemini 4", "Claude Opus"
            ),
            "b",
        )
        # Ordinals, including ones whose only comparative marker is
        # the fronted construction itself — the marker names the
        # shape ("with the second comes ..."), not the bare verb,
        # so the bare ordinal lands too:
        self.assertEqual(
            _fact_side(
                "And with the second comes the prize.", "Gemini 4", "Claude Opus"
            ),
            "b",
        )
        self.assertEqual(
            _fact_side(
                "And with the first comes the prize.", "Gemini 4", "Claude Opus"
            ),
            "a",
        )
        self.assertEqual(
            _fact_side(
                "And with the second went the prize.", "Gemini 4", "Claude Opus"
            ),
            "b",
        )
        self.assertEqual(
            _fact_side(
                "And with the second arrived the package.", "Gemini 4", "Claude Opus"
            ),
            "b",
        )
        self.assertEqual(
            _fact_side(
                "And with the second goes the trophy.", "Gemini 4", "Claude Opus"
            ),
            "b",
        )
        # The marker does not leak onto plain "come" sentences: a
        # bare verb is no marker, so the context gate keeps them
        # shared — only the fronted construction counts.
        self.assertEqual(
            _fact_side("The first comes home.", "Gemini 4", "Claude Opus"), "shared"
        )
        self.assertEqual(
            _fact_side(
                "The first comes with a free trial.", "Gemini 4", "Claude Opus"
            ),
            "shared",
        )
        self.assertEqual(
            _fact_side(
                "The first comes after the install.", "Gemini 4", "Claude Opus"
            ),
            "shared",
        )
        self.assertEqual(
            _fact_side(
                "The tool comes with the second prize.", "Gemini 4", "Claude Opus"
            ),
            "shared",
        )
        self.assertEqual(
            _fact_side(
                "It arrives with the first update.", "Gemini 4", "Claude Opus"
            ),
            "shared",
        )
        self.assertEqual(
            _fact_side(
                "The first step comes with the setup.", "Gemini 4", "Claude Opus"
            ),
            "shared",
        )
        # Adverb mixes read through — between pointer and verb, and
        # between verb and its object — and so does a parenthetical
        # contrast after the pointer:
        self.assertEqual(
            _fact_side(
                "And with the latter clearly comes the prize.", "Gemini 4", "Claude Opus"
            ),
            "b",
        )
        self.assertEqual(
            _fact_side(
                "And with the latter very clearly comes the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "b",
        )
        self.assertEqual(
            _fact_side(
                "And with the latter comes quickly the prize.", "Gemini 4", "Claude Opus"
            ),
            "b",
        )
        self.assertEqual(
            _fact_side(
                "And with the latter, unlike the former, comes the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "b",
        )
        # A two-clause fact now reads both its subjects, so it goes
        # shared-"both" — the honest reading for two claims about
        # two sides (was A, by misreading the latter as an object).
        self.assertEqual(
            _fact_side(
                "The former wins, and with the latter comes the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "shared",
        )
        self.assertEqual(
            _fact_side_detail(
                "The former wins, and with the latter comes the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            ("shared", "both"),
        )
        # An unattributed first clause does not stop the
        # accompaniment: the only subject pointer is the latter.
        self.assertEqual(
            _fact_side(
                "It is cheap, and with the latter comes the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "b",
        )
        # The guard never fires on a genuine object — the word
        # before "with" is a verb or a noun, no leader — so the
        # Run 52 repairs still hold:
        self.assertEqual(
            _fact_side(
                "The former contrasts with the latter wins the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "a",
        )
        self.assertEqual(
            _fact_side(
                "The former works with the latter on the project.",
                "Gemini 4",
                "Claude Opus",
            ),
            "a",
        )
        self.assertEqual(
            _fact_side(
                "The former works with the latter to win the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "a",
        )
        self.assertEqual(
            _fact_side(
                "It is cheap, with the latter close behind.", "Gemini 4", "Claude Opus"
            ),
            "shared",
        )
        self.assertEqual(
            _fact_side(
                "It is cheap, and with the latter close behind.", "Gemini 4", "Claude Opus"
            ),
            "shared",
        )
        self.assertEqual(
            _fact_side(
                "The former, with the latter, wins.", "Gemini 4", "Claude Opus"
            ),
            "a",
        )
        self.assertEqual(
            _fact_side(
                "The latter, with the former, wins.", "Gemini 4", "Claude Opus"
            ),
            "b",
        )
        # A bare fragment with no verb after the pointer fails
        # closed — and so does a participial with no object after
        # it. But a participial WITH an object now lands: the comma
        # before "with" is a clause boundary (Run 55), so "It is
        # fast, with the latter winning the race." reads like the
        # leader case "And with the latter winning the race.", which
        # was already side B before this run (a participle reads as
        # a verb everywhere else in the gate — "The latter winning
        # the race." is side B too). Deliberate semantic change,
        # not a regression.
        self.assertEqual(
            _fact_side(
                "And with the latter comes.", "Gemini 4", "Claude Opus"
            ),
            "shared",
        )
        self.assertEqual(
            _fact_side(
                "It is fast, with the latter winning.", "Gemini 4", "Claude Opus"
            ),
            "shared",
        )
        self.assertEqual(
            _fact_side(
                "It is fast, with the latter winning the race.", "Gemini 4", "Claude Opus"
            ),
            "b",
        )
        # Run 55: the four residual edges above are now fixed in
        # this run (deliberate semantic change — the pins below
        # replace the Run 54 shared pins). A bare-noun object, an
        # unknown verb, and an ordinal whose inversion verb is
        # "follow" / "appear" all land on their true subject now.
        self.assertEqual(
            _fact_side(
                "And with the latter comes victory.", "Gemini 4", "Claude Opus"
            ),
            "b",
        )
        self.assertEqual(
            _fact_side(
                "And with the former comes victory.", "Gemini 4", "Claude Opus"
            ),
            "a",
        )
        self.assertEqual(
            _fact_side(
                "And with the latter outshines the prize.", "Gemini 4", "Claude Opus"
            ),
            "b",
        )
        self.assertEqual(
            _fact_side(
                "And with the former outshines the prize.", "Gemini 4", "Claude Opus"
            ),
            "a",
        )
        self.assertEqual(
            _fact_side(
                "And with the second follows the prize.", "Gemini 4", "Claude Opus"
            ),
            "b",
        )
        self.assertEqual(
            _fact_side(
                "And with the second appears the prize.", "Gemini 4", "Claude Opus"
            ),
            "b",
        )
        # The helper itself, directly: a verb + article object is
        # an accompaniment, and so is a verb + bare-noun object or
        # an unknown verb + article object — anything else is not.
        self.assertTrue(_is_fronted_accompaniment(["comes", "the", "prize"]))
        self.assertTrue(_is_fronted_accompaniment(["comes", "a", "prize"]))
        self.assertTrue(_is_fronted_accompaniment(["comes", "quickly", "the", "prize"]))
        self.assertFalse(_is_fronted_accompaniment(["close", "behind"]))
        self.assertFalse(_is_fronted_accompaniment(["comes"]))
        self.assertTrue(_is_fronted_accompaniment(["comes", "victory"]))
        self.assertTrue(_is_fronted_accompaniment(["outshines", "the", "prize"]))
        self.assertFalse(_is_fronted_accompaniment(["comes", "home"]))
        self.assertFalse(_is_fronted_accompaniment(["comes", "today"]))
        self.assertFalse(_is_fronted_accompaniment([]))

    def test_fact_side_fronted_with_bare_noun_and_unknown_verb(self):
        # Run 55: the Run 54 residual edges — a bare-noun object
        # ("comes victory") and an unknown verb ("outshines the
        # prize") in a fronted "with" phrase. The probe measured
        # all headline cases shared before the change
        # (/tmp/probe_run55_residual.py).
        for leader in (
            "And",
            "But",
            "So",
            "Then",
            "Also",
            "Yet",
            "However,",
            "Still,",
            "Now",
            "Well,",
            "Even",
            "Just",
            "Only",
        ):
            self.assertEqual(
                _fact_side(
                    f"{leader} with the latter comes victory.",
                    "Gemini 4",
                    "Claude Opus",
                ),
                "b",
            )
            self.assertEqual(
                _fact_side(
                    f"{leader} with the former comes victory.",
                    "Gemini 4",
                    "Claude Opus",
                ),
                "a",
            )
            self.assertEqual(
                _fact_side(
                    f"{leader} with the latter outshines the prize.",
                    "Gemini 4",
                    "Claude Opus",
                ),
                "b",
            )
            self.assertEqual(
                _fact_side(
                    f"{leader} with the former outshines the prize.",
                    "Gemini 4",
                    "Claude Opus",
                ),
                "a",
            )
        # More bare nouns, and the indefinite article on the
        # unknown-verb side:
        for noun in ("defeat", "success", "glory", "fame", "rain", "hope"):
            self.assertEqual(
                _fact_side(
                    f"And with the latter comes {noun}.", "Gemini 4", "Claude Opus"
                ),
                "b",
            )
        self.assertEqual(
            _fact_side(
                "And with the latter outshines a prize.", "Gemini 4", "Claude Opus"
            ),
            "b",
        )
        # Other unknown verbs read the same way — the shape, not
        # the list, proves the verb slot:
        self.assertEqual(
            _fact_side(
                "And with the latter trounces the prize.", "Gemini 4", "Claude Opus"
            ),
            "b",
        )
        self.assertEqual(
            _fact_side(
                "And with the latter eclipses the prize.", "Gemini 4", "Claude Opus"
            ),
            "b",
        )
        # Ordinals, including the unknown verb — Run 61: the marker
        # now names the shape, not the verb list, so the ordinal form
        # lands the way the pronoun form already did (shared before
        # Run 61 — "the marker cannot name an unknown verb").
        self.assertEqual(
            _fact_side(
                "And with the second comes victory.", "Gemini 4", "Claude Opus"
            ),
            "b",
        )
        self.assertEqual(
            _fact_side(
                "And with the first comes victory.", "Gemini 4", "Claude Opus"
            ),
            "a",
        )
        self.assertEqual(
            _fact_side(
                "And with the second outshines the prize.", "Gemini 4", "Claude Opus"
            ),
            "b",
        )
        # Adverb mixes and the parenthetical contrast read through:
        self.assertEqual(
            _fact_side(
                "And with the latter clearly comes victory.", "Gemini 4", "Claude Opus"
            ),
            "b",
        )
        self.assertEqual(
            _fact_side(
                "And with the latter clearly outshines the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "b",
        )
        self.assertEqual(
            _fact_side(
                "And with the latter, unlike the former, comes victory.",
                "Gemini 4",
                "Claude Opus",
            ),
            "b",
        )
        self.assertEqual(
            _fact_side(
                "And with the latter, unlike the former, outshines the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "b",
        )
        # A two-clause fact reads both its subjects, the Run 53 way:
        self.assertEqual(
            _fact_side(
                "The former wins, and with the latter comes victory.",
                "Gemini 4",
                "Claude Opus",
            ),
            "shared",
        )
        self.assertEqual(
            _fact_side_detail(
                "The former wins, and with the latter comes victory.",
                "Gemini 4",
                "Claude Opus",
            ),
            ("shared", "both"),
        )
        # An unattributed first clause does not stop the
        # accompaniment:
        self.assertEqual(
            _fact_side(
                "It is cheap, and with the latter comes victory.",
                "Gemini 4",
                "Claude Opus",
            ),
            "b",
        )
        self.assertEqual(
            _fact_side(
                "It is cheap, and with the latter outshines the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "b",
        )
        # The bare noun is a real noun, not an adverbial: every
        # denylist word after the verb still fails closed, so the
        # Run 52 repair holds with a bare object too.
        for word in (
            "home",
            "today",
            "tomorrow",
            "back",
            "here",
            "there",
            "ahead",
            "behind",
            "well",
            "soon",
            "late",
            "together",
            "first",
            "last",
        ):
            self.assertEqual(
                _fact_side(
                    f"And with the latter comes {word}.", "Gemini 4", "Claude Opus"
                ),
                "shared",
            )
        # Verb/noun homographs fail closed on the bare-noun path —
        # "change", "help", "praise" and "support" are listed verbs,
        # so they cannot be read as bare objects — but the article
        # disambiguates them, so the article form still lands:
        for word in ("change", "help", "praise", "support"):
            self.assertEqual(
                _fact_side(
                    f"And with the latter comes {word}.", "Gemini 4", "Claude Opus"
                ),
                "shared",
            )
            self.assertEqual(
                _fact_side(
                    f"And with the latter comes the {word}.", "Gemini 4", "Claude Opus"
                ),
                "b",
            )
        # The unknown-verb shape still fails closed on a noun in
        # the verb slot with no article after it — the article check
        # is what saves those — and on a dislocated subject:
        self.assertEqual(
            _fact_side(
                "And with the latter CEO wins the prize.", "Gemini 4", "Claude Opus"
            ),
            "shared",
        )
        self.assertEqual(
            _fact_side(
                "And with the latter step wins the prize.", "Gemini 4", "Claude Opus"
            ),
            "shared",
        )
        self.assertEqual(
            _fact_side(
                "And with the latter family wins the prize.", "Gemini 4", "Claude Opus"
            ),
            "shared",
        )
        self.assertEqual(
            _fact_side(
                "And with the latter daily wins the prize.", "Gemini 4", "Claude Opus"
            ),
            "shared",
        )
        self.assertEqual(
            _fact_side(
                "And with the latter model wins the prize.", "Gemini 4", "Claude Opus"
            ),
            "shared",
        )
        self.assertEqual(
            _fact_side(
                "And with the latter, CEO of the firm, wins the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "shared",
        )
        # The trade-off, pinned: a noun in the verb slot followed
        # by an article object is ungrammatical English, so the
        # shape reads it as a verb — the Run 41 philosophy, one
        # clause further out.
        self.assertEqual(
            _fact_side(
                "And with the latter CEO the prize wins.", "Gemini 4", "Claude Opus"
            ),
            "b",
        )

    def test_fact_side_fronted_with_ordinal_follow_appear(self):
        # Run 55: "follow" / "appear" join the fronted-construction
        # marker, so an ordinal fact in that shape consults its
        # ordinals — the kind gate already read them (probe:
        # kind "verb", context False before the change).
        for verb in ("follows", "appears", "followed", "appeared"):
            self.assertEqual(
                _fact_side(
                    f"And with the second {verb} the prize.", "Gemini 4", "Claude Opus"
                ),
                "b",
            )
            self.assertEqual(
                _fact_side(
                    f"And with the first {verb} the prize.", "Gemini 4", "Claude Opus"
                ),
                "a",
            )
        self.assertEqual(
            _fact_side_detail(
                "And with the second follows the prize.", "Gemini 4", "Claude Opus"
            ),
            ("b", "pronoun"),
        )
        # Adverbs between ordinal and verb read through the marker
        # now — "-ly" adverbs and "very", up to two:
        self.assertEqual(
            _fact_side(
                "And with the second clearly comes the prize.", "Gemini 4", "Claude Opus"
            ),
            "b",
        )
        self.assertEqual(
            _fact_side(
                "And with the second quickly follows the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "b",
        )
        self.assertEqual(
            _fact_side(
                "And with the second very clearly comes the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "b",
        )
        # A non-"-ly" adverb now reads through the marker's adverb
        # slot too — Run 61: the slot is built from the same set the
        # kind gate skips, so "quite" lands the way "clearly"
        # already did (shared before Run 61).
        self.assertEqual(
            _fact_side(
                "And with the second quite follows the prize.", "Gemini 4", "Claude Opus"
            ),
            "b",
        )
        # The marker still does not leak onto plain "follow" /
        # "appear" sentences, or onto a relative clause — the
        # backward rule reads the ordinal as the object of "with":
        self.assertEqual(
            _fact_side("The first follows the setup.", "Gemini 4", "Claude Opus"),
            "shared",
        )
        self.assertEqual(
            _fact_side(
                "The first appears in the report.", "Gemini 4", "Claude Opus"
            ),
            "shared",
        )
        self.assertEqual(
            _fact_side(
                "The first step follows the setup.", "Gemini 4", "Claude Opus"
            ),
            "shared",
        )
        self.assertEqual(
            _fact_side(
                "The first appears with the second prize.", "Gemini 4", "Claude Opus"
            ),
            "shared",
        )
        self.assertEqual(
            _fact_side(
                "The guide ships with the first appears in the index.",
                "Gemini 4",
                "Claude Opus",
            ),
            "shared",
        )
        self.assertEqual(
            _fact_side(
                "The update comes with the first clearly appears in the report.",
                "Gemini 4",
                "Claude Opus",
            ),
            "shared",
        )
        self.assertEqual(
            _fact_side(
                "The first clearly comes home.", "Gemini 4", "Claude Opus"
            ),
            "shared",
        )

    def test_fact_side_fronted_with_shape_marker(self):
        # Run 61: the fronted-"with" marker now names the shape
        # [with the ordinal, verb, article/bare object] instead of
        # a list of seven verbs — so an ordinal lands wherever a
        # pronoun already did. Before Run 61 the headline cases
        # below stayed shared (probe-measured: kind "verb",
        # context False); the dislocated-subject case was already
        # "a" via "wins" being a marker (stash-verified), and the
        # leak controls were already shared.
        # Unknown verbs, both directions, article object:
        for verb in ("outshines", "eclipses", "trounces", "dwarfs", "surpasses"):
            self.assertEqual(
                _fact_side(
                    f"And with the second {verb} the prize.", "Gemini 4", "Claude Opus"
                ),
                "b",
            )
            self.assertEqual(
                _fact_side(
                    f"And with the first {verb} the prize.", "Gemini 4", "Claude Opus"
                ),
                "a",
            )
        self.assertEqual(
            _fact_side_detail(
                "And with the second outshines the prize.", "Gemini 4", "Claude Opus"
            ),
            ("b", "pronoun"),
        )
        # Unknown verbs, bare-noun object:
        for noun in ("victory", "success", "glory"):
            self.assertEqual(
                _fact_side(
                    f"And with the second outshines {noun}.", "Gemini 4", "Claude Opus"
                ),
                "b",
            )
            self.assertEqual(
                _fact_side(
                    f"And with the first outshines {noun}.", "Gemini 4", "Claude Opus"
                ),
                "a",
            )
        # Every non-"-ly" adverb the kind gate skips reads through
        # the marker's adverb slot too — the loop runs over the live
        # set, so a later curation is covered by the same test:
        for adv in sorted(w for w in _POINTER_ADVERBS if not w.endswith("ly")):
            self.assertEqual(
                _fact_side(
                    f"And with the second {adv} follows the prize.",
                    "Gemini 4",
                    "Claude Opus",
                ),
                "b",
            )
            self.assertEqual(
                _fact_side(
                    f"And with the first {adv} follows the prize.",
                    "Gemini 4",
                    "Claude Opus",
                ),
                "a",
            )
        # Detail pins for the headline adverbs:
        for adv in ("quite", "pretty", "just", "still", "even", "rather", "somewhat"):
            self.assertEqual(
                _fact_side(
                    f"And with the second {adv} follows the prize.",
                    "Gemini 4",
                    "Claude Opus",
                ),
                "b",
            )
        # Adverb + unknown verb together, and two adverbs:
        self.assertEqual(
            _fact_side(
                "And with the second quite outshines the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "b",
        )
        self.assertEqual(
            _fact_side(
                "And with the second very clearly outshines the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "b",
        )
        self.assertEqual(
            _fact_side(
                "And with the second quite clearly follows the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "b",
        )
        # A comma at either joint of the shape, and an adverb after
        # the verb, all read through:
        self.assertEqual(
            _fact_side(
                "In the end, with the second, outshines the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "b",
        )
        self.assertEqual(
            _fact_side(
                "And with the second, clearly, outshines the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "b",
        )
        self.assertEqual(
            _fact_side(
                "And with the second follows clearly the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "b",
        )
        self.assertEqual(
            _fact_side(
                "And with the second outshines clearly victory.",
                "Gemini 4",
                "Claude Opus",
            ),
            "b",
        )
        # All 13 leaders, both directions, unknown verb and
        # non-"-ly" adverb:
        for leader in (
            "And", "But", "So", "Then", "Now", "Well", "Also", "Yet",
            "However", "Still", "Even", "Just", "Only",
        ):
            self.assertEqual(
                _fact_side(
                    f"{leader} with the second outshines the prize.",
                    "Gemini 4",
                    "Claude Opus",
                ),
                "b",
            )
            self.assertEqual(
                _fact_side(
                    f"{leader} with the first outshines the prize.",
                    "Gemini 4",
                    "Claude Opus",
                ),
                "a",
            )
            self.assertEqual(
                _fact_side(
                    f"{leader} with the second quite follows the prize.",
                    "Gemini 4",
                    "Claude Opus",
                ),
                "b",
            )
        # An unattributed first clause does not stop the
        # accompaniment:
        self.assertEqual(
            _fact_side(
                "It is cheap, and with the second outshines the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "b",
        )
        # The shape is still the guard — every leak control below
        # stays shared:
        # a noun in the verb slot with no article after it:
        self.assertEqual(
            _fact_side(
                "And with the second CEO wins the prize.", "Gemini 4", "Claude Opus"
            ),
            "shared",
        )
        self.assertEqual(
            _fact_side(
                "And with the second model wins the prize.", "Gemini 4", "Claude Opus"
            ),
            "shared",
        )
        # a determiner in the verb slot (dislocated subject) — the
        # other pointer is the subject there, so it lands on its
        # side, never on the ordinal's: probe-settled, and the
        # marker itself never fires on it (stash-verified: "a"
        # before Run 61 too, via "wins" being a marker):
        self.assertEqual(
            _fact_side(
                "And with the second, the first wins the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "a",
        )
        self.assertEqual(
            _fact_side(
                "And with the second, the first runs the race.",
                "Gemini 4",
                "Claude Opus",
            ),
            "shared",
        )
        # a bare fragment, and a bare denylist word after the verb:
        self.assertEqual(
            _fact_side(
                "And with the second comes.", "Gemini 4", "Claude Opus"
            ),
            "shared",
        )
        for word in sorted(_FRONTED_ACCOMPANIMENT_NON_NOUNS):
            self.assertEqual(
                _fact_side(
                    f"And with the second outshines {word}.",
                    "Gemini 4",
                    "Claude Opus",
                ),
                "shared",
            )
        # verb/noun homographs fail closed on the bare-noun path,
        # but the article disambiguates them:
        for word in ("change", "help", "praise", "support"):
            self.assertEqual(
                _fact_side(
                    f"And with the second outshines {word}.", "Gemini 4", "Claude Opus"
                ),
                "shared",
            )
            self.assertEqual(
                _fact_side(
                    f"And with the second outshines the {word}.",
                    "Gemini 4",
                    "Claude Opus",
                ),
                "b",
            )
        # a comma after the verb is a joint of the shape now (Run
        # 62) — the pin below flipped shared -> "b" — and a third
        # adverb still fails closed (the Run 42 cap):
        self.assertEqual(
            _fact_side(
                "And with the second outshines, the prize.", "Gemini 4", "Claude Opus"
            ),
            "b",
        )
        self.assertEqual(
            _fact_side(
                "And with the second very clearly quite outshines the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "shared",
        )
        # a relative clause, a mid-clause "with the ordinal", and a
        # plain sequence fact never consult their ordinals:
        self.assertEqual(
            _fact_side(
                "The guide ships with the first, appears in the index.",
                "Gemini 4",
                "Claude Opus",
            ),
            "shared",
        )
        self.assertEqual(
            _fact_side(
                "The box comes with the first, contains the manual.",
                "Gemini 4",
                "Claude Opus",
            ),
            "shared",
        )
        self.assertEqual(
            _fact_side(
                "The first appears with the second prize.", "Gemini 4", "Claude Opus"
            ),
            "shared",
        )
        self.assertEqual(
            _fact_side(
                "The first clearly comes home.", "Gemini 4", "Claude Opus"
            ),
            "shared",
        )
        # no leader and no punctuation before "with" is not a
        # fronted phrase at all:
        self.assertEqual(
            _fact_side(
                "With the second, outshines the prize.", "Gemini 4", "Claude Opus"
            ),
            "shared",
        )

    def test_fact_side_fronted_with_punctuation_lead_in(self):
        # Run 55: the same clause-ending punctuation that rescues
        # a fronted dative rescues a fronted "with" phrase too —
        # "In the end, with the latter comes the prize." The probe
        # measured both shared before the change
        # (/tmp/probe_run55_residual.py).
        for lead_in in (
            "In the end,",
            "At the end of the day,",
            "After the break,",
            "In the end;",
            "Finally,",
            "Note:",
            "In the end:",
            "One thing is clear:",
        ):
            self.assertEqual(
                _fact_side(
                    f"{lead_in} with the latter comes the prize.",
                    "Gemini 4",
                    "Claude Opus",
                ),
                "b",
            )
            self.assertEqual(
                _fact_side(
                    f"{lead_in} with the former comes the prize.",
                    "Gemini 4",
                    "Claude Opus",
                ),
                "a",
            )
        self.assertEqual(
            _fact_side_detail(
                "In the end, with the latter comes the prize.", "Gemini 4", "Claude Opus"
            ),
            ("b", "pronoun"),
        )
        # Ordinals land too — "come" is already in the narrow
        # marker, so the ordinal dative behind a lead-in lands:
        self.assertEqual(
            _fact_side(
                "Note: with the second comes the prize.", "Gemini 4", "Claude Opus"
            ),
            "b",
        )
        self.assertEqual(
            _fact_side(
                "Note: with the first comes the prize.", "Gemini 4", "Claude Opus"
            ),
            "a",
        )
        # A two-clause fact reads both its subjects, the Run 53 way:
        self.assertEqual(
            _fact_side(
                "The former wins, with the latter comes the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "shared",
        )
        self.assertEqual(
            _fact_side_detail(
                "The former wins, with the latter comes the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            ("shared", "both"),
        )
        # The Run 52 repair still holds behind punctuation — the
        # accompaniment check is load-bearing, and a closing comma
        # after the pointer means the phrase was parenthetical:
        self.assertEqual(
            _fact_side(
                "It is cheap, with the latter close behind.", "Gemini 4", "Claude Opus"
            ),
            "shared",
        )
        self.assertEqual(
            _fact_side(
                "It is cheap: with the latter close behind.", "Gemini 4", "Claude Opus"
            ),
            "shared",
        )
        self.assertEqual(
            _fact_side(
                "The former, with the latter, wins the prize.", "Gemini 4", "Claude Opus"
            ),
            "a",
        )
        self.assertEqual(
            _fact_side(
                "The latter, with the former, wins the prize.", "Gemini 4", "Claude Opus"
            ),
            "b",
        )
        # Run 56: the residual edges above are now fixed — the
        # close guard reads the clause, not just the comma. A
        # lead-in with no verb-less subject before "with" is only
        # a pause or a parenthetical contrast, so the pointer reads
        # its verb (Run 55 pins flipped — deliberate change,
        # probe-measured in /tmp/probe_run56_close_guard.py).
        self.assertEqual(
            _fact_side(
                "In the end, with the latter, comes the prize.", "Gemini 4", "Claude Opus"
            ),
            "b",
        )
        self.assertEqual(
            _fact_side(
                "Note: with the latter, unlike the former, comes the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "b",
        )
        self.assertEqual(
            _fact_side(
                "In the end, with the latter, unlike the former, comes the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "b",
        )
        self.assertEqual(
            _fact_side_detail(
                "In the end, with the latter, comes the prize.", "Gemini 4", "Claude Opus"
            ),
            ("b", "pronoun"),
        )
        # Ordinals land behind the pause comma too — the marker
        # pattern tolerates the comma now (Run 56), and the kind
        # gate already read through it:
        self.assertEqual(
            _fact_side(
                "In the end, with the second, comes the prize.", "Gemini 4", "Claude Opus"
            ),
            "b",
        )
        self.assertEqual(
            _fact_side(
                "Note: with the second, unlike the first, comes the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "b",
        )
        self.assertEqual(
            _fact_side(
                "And with the second, clearly comes the prize.", "Gemini 4", "Claude Opus"
            ),
            "b",
        )
        # A finished clause before "with" makes it two clauses,
        # comma or not — the Run 53 way:
        self.assertEqual(
            _fact_side_detail(
                "The former wins, with the latter, comes the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            ("shared", "both"),
        )
        # A pointer in an earlier sentence never blocks a later
        # fronted phrase:
        self.assertEqual(
            _fact_side(
                "The former, slow and steady. In the end, with the latter, comes the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "b",
        )

    def test_fact_side_fronted_with_close_guard(self):
        # Run 56: the close guard is shared by both halves now and
        # reads the clause, not just the comma. A comma after the
        # pointer closes the "with" phrase only when the clause
        # before it already has a comparative pointer as its
        # subject still waiting for its verb — the verb after the
        # comma is that subject's. The probe measured the leader
        # half shared-"both" and the repair "a" before the change
        # (/tmp/probe_run56_close_guard.py, /tmp/probe_run56b_edges.py).
        for leader in ("And", "But", "So", "Then", "Also", "Yet", "Only"):
            self.assertEqual(
                _fact_side(
                    f"The former, {leader.lower()} with the latter, wins the prize.",
                    "Gemini 4",
                    "Claude Opus",
                ),
                "a",
            )
            self.assertEqual(
                _fact_side(
                    f"The latter, {leader.lower()} with the former, wins the prize.",
                    "Gemini 4",
                    "Claude Opus",
                ),
                "b",
            )
        # The parenthetical-inside-parenthetical: the verb still
        # belongs to the outer subject, even with a contrast
        # parenthetical between the pointer and the verb.
        self.assertEqual(
            _fact_side(
                "The former, and with the latter, unlike the former, wins the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "a",
        )
        self.assertEqual(
            _fact_side(
                "The latter, and with the former, unlike the latter, wins the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "b",
        )
        # Ordinals get the same guard:
        self.assertEqual(
            _fact_side(
                "The first, and with the second, wins the prize.", "Gemini 4", "Claude Opus"
            ),
            "a",
        )
        self.assertEqual(
            _fact_side(
                "The second, and with the first, wins the prize.", "Gemini 4", "Claude Opus"
            ),
            "b",
        )
        # A subject that already has its verb is a finished clause
        # — the verb after the comma belongs to the pointer, so the
        # fact reads both subjects:
        self.assertEqual(
            _fact_side_detail(
                "The former wins, and with the latter, comes the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            ("shared", "both"),
        )
        self.assertEqual(
            _fact_side_detail(
                "The former is slow, with the latter, comes the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            ("shared", "both"),
        )
        # The Run 52 repair still holds behind the leader half too:
        self.assertEqual(
            _fact_side_detail(
                "The former, and with the latter, wins the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            ("a", "pronoun"),
        )
        # Residual edges, pinned (safe direction): a garden-path
        # comma + adverb after the pointer still fails to the
        # earlier subject — "surprisingly comes the prize" reads
        # like the repair, and the verb after it cannot be told
        # from a transitive one without a bigger verb model.
        self.assertEqual(
            _fact_side(
                "The former, with the latter, surprisingly, comes the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "a",
        )
        # Run 57: the Run 56 pin, fixed — the Run 52 shape rule
        # read "and with the former" as a verb phrase of the
        # latter, so the latter misread as a second subject and
        # the fact landed shared-"both". The verb slot is now
        # validated (leader check + prior-object guard), so the
        # latter stays the object of "beats" and the fact lands
        # on side A.
        self.assertEqual(
            _fact_side_detail(
                "The former beats the latter, and with the former comes the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            ("a", "pronoun"),
        )

    def test_fact_side_shape_rule_verb_slot(self):
        # Run 57: the Run 56 pin — the shape rules' verb slot is
        # validated now. "The former beats the latter, and with the
        # former comes the prize." was shared-"both": the conjunction
        # "and" read as the verb slot of the Run 52 rule and the
        # latter misread as a second subject. The probe measured all
        # 13 leaders, both directions, all four prepositions, the
        # adverb variants and the unknown-verb preceders shared-"both"
        # before the change (/tmp/probe_run57_shape_verb_slot.py,
        # /tmp/probe_run57b_trace.py, /tmp/probe_run57c_edges.py,
        # /tmp/probe_run57d_skip.py).
        for leader in (
            "and", "but", "so", "then", "also", "yet", "however",
            "still", "now", "well", "even", "just", "only",
        ):
            self.assertEqual(
                _fact_side(
                    f"The former beats the latter, {leader} with the former comes the prize.",
                    "Gemini 4",
                    "Claude Opus",
                ),
                "a",
            )
            self.assertEqual(
                _fact_side(
                    f"The latter beats the former, {leader} with the latter comes the prize.",
                    "Gemini 4",
                    "Claude Opus",
                ),
                "b",
            )
        self.assertEqual(
            _fact_side_detail(
                "The former beats the latter, and with the former comes the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            ("a", "pronoun"),
        )
        self.assertEqual(
            _fact_side_detail(
                "The latter beats the former, and with the latter comes the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            ("b", "pronoun"),
        )
        # The other prepositions take the same guard, "to" included
        # (a fronted dative behind a leader, not an object):
        for prep, verb in (("from", "comes"), ("against", "comes"), ("to", "belongs")):
            self.assertEqual(
                _fact_side(
                    f"The former beats the latter, and {prep} the former {verb} the prize.",
                    "Gemini 4",
                    "Claude Opus",
                ),
                "a",
            )
            self.assertEqual(
                _fact_side(
                    f"The latter beats the former, and {prep} the latter {verb} the prize.",
                    "Gemini 4",
                    "Claude Opus",
                ),
                "b",
            )
        # An adverb between the leader and the preposition, and one
        # between the pointer and its verb, both read through:
        self.assertEqual(
            _fact_side(
                "The former beats the latter, and clearly with the former comes the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "a",
        )
        self.assertEqual(
            _fact_side(
                "The former beats the latter, and with the former clearly comes the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "a",
        )
        # Ordinals get the same guard ("beats" is the marker, so
        # context holds; "belongs" is one too, Run 53):
        self.assertEqual(
            _fact_side(
                "The first beats the second, and with the first comes the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "a",
        )
        self.assertEqual(
            _fact_side(
                "The second beats the first, and with the second comes the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "b",
        )
        self.assertEqual(
            _fact_side(
                "The first beats the second, and to the first belongs the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "a",
        )
        # An unknown verb before the pointer counts too — the verb
        # list cannot know every verb (Run 41), so any word that is
        # none of the things the gate knows is read as the verb:
        self.assertEqual(
            _fact_side(
                "The former trounces the latter, and with the former comes the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "a",
        )
        self.assertEqual(
            _fact_side(
                "The former trounces the latter, still with the former comes the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "a",
        )
        self.assertEqual(
            _fact_side(
                "The former eclipses the latter, and with the former comes the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "a",
        )
        # The same hole in the direct-object rule: a two-clause
        # fact whose second clause re-states the first subject.
        self.assertEqual(
            _fact_side(
                "The former beats the latter and the former wins.",
                "Gemini 4",
                "Claude Opus",
            ),
            "a",
        )
        self.assertEqual(
            _fact_side(
                "The former beats the latter, and the former wins.",
                "Gemini 4",
                "Claude Opus",
            ),
            "a",
        )
        self.assertEqual(
            _fact_side(
                "The latter beats the former and the latter wins.",
                "Gemini 4",
                "Claude Opus",
            ),
            "b",
        )
        # "the other" in the shape is not a resolvable pointer, so
        # its win does not attribute to a side — the only resolved
        # subject is the former:
        self.assertEqual(
            _fact_side(
                "The former beats the latter and the other wins.",
                "Gemini 4",
                "Claude Opus",
            ),
            "a",
        )
        self.assertEqual(
            _fact_side(
                "The former beats the latter, and with the other comes the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "a",
        )
        # A repeat pointer's second clause is now read, not invisible
        # (Run 69): the first occurrence used to be the only one
        # evaluated, so "the latter" here read only as the object of
        # "beats" and the fact landed on A. Every occurrence is now
        # consulted, so the second clause's subject counts too — two
        # claims about two sides is shared-"both", the Run 53 way.
        # The participial twin ("with the latter winning the race")
        # is the same shape: "winning" stems to "win", so the latter
        # is a subject there too. "the other" stays unresolvable, so
        # those pins above are untouched.
        self.assertEqual(
            _fact_side(
                "The former beats the latter, and the latter wins.",
                "Gemini 4",
                "Claude Opus",
            ),
            "shared",
        )
        self.assertEqual(
            _fact_side(
                "The former beats the latter, with the latter winning the race.",
                "Gemini 4",
                "Claude Opus",
            ),
            "shared",
        )
        self.assertEqual(
            _fact_side(
                "The first beats the second, and the second wins.",
                "Gemini 4",
                "Claude Opus",
            ),
            "shared",
        )
        # The compound subject still reads shared-"both": the leader
        # there joins two subjects, it does not pretend to be a verb.
        self.assertEqual(
            _fact_side(
                "The former and the latter win the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "shared",
        )
        self.assertEqual(
            _fact_side(
                "The latter and the former win the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "shared",
        )
        # The parenthetical "[leader] with the <pointer>" is skipped,
        # so a subject-waiting pointer reads the verb after it closes
        # — the former reads "wins" here, not the shape:
        self.assertEqual(
            _fact_side(
                "The former, and with the latter, wins the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "a",
        )
        self.assertEqual(
            _fact_side(
                "The latter, and with the former, wins the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "b",
        )
        self.assertEqual(
            _fact_side(
                "The former, and clearly with the latter, wins the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "a",
        )
        self.assertEqual(
            _fact_side(
                "The former, and with the latter, clearly wins the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "a",
        )
        self.assertEqual(
            _fact_side(
                "The former, and with the other, wins the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "a",
        )
        # The bare parenthetical without a leader reads the same way:
        self.assertEqual(
            _fact_side(
                "The former with the latter wins.",
                "Gemini 4",
                "Claude Opus",
            ),
            "a",
        )
        self.assertEqual(
            _fact_side(
                "The latter with the former wins.",
                "Gemini 4",
                "Claude Opus",
            ),
            "b",
        )
        # The clause-boundary cut: a word in an earlier sentence, or
        # a label before a colon, never counts as the verb before
        # this pointer — but two sentences with two subjects still
        # read shared-"both" (the Run 56 way).
        self.assertEqual(
            _fact_side(
                "X beats Y. The latter outshines the other.",
                "Gemini 4",
                "Claude Opus",
            ),
            "b",
        )
        self.assertEqual(
            _fact_side(
                "Note: the latter contrasts with the former.",
                "Gemini 4",
                "Claude Opus",
            ),
            "b",
        )
        self.assertEqual(
            _fact_side(
                "The guide ships. The former contrasts with the latter.",
                "Gemini 4",
                "Claude Opus",
            ),
            "a",
        )
        self.assertEqual(
            _fact_side(
                "The former is slow. The latter contrasts with the former.",
                "Gemini 4",
                "Claude Opus",
            ),
            "shared",
        )
        # A leader before the pointer does NOT make it an object —
        # it joins, so a subject after "and" still reads its verb:
        self.assertEqual(
            _fact_side(
                "It is cheap, and the latter contrasts with the former.",
                "Gemini 4",
                "Claude Opus",
            ),
            "b",
        )
        # Two-leader stacks already failed closed before this run
        # (the second leader is not a preposition, so the shape
        # never fired) — pinned so the new skip cannot change them:
        self.assertEqual(
            _fact_side(
                "The former beats the latter, and so with the former comes the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "a",
        )
        self.assertEqual(
            _fact_side(
                "The former beats the latter, and then with the former comes the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "a",
        )
        # A bare fragment after the parenthetical has no verb to
        # read — shared, the safe direction:
        self.assertEqual(
            _fact_side(
                "The former, and with the latter.",
                "Gemini 4",
                "Claude Opus",
            ),
            "shared",
        )
        # Run 58: the direct-object backward rule fixes the residual
        # above — "beats the latter wins" no longer reads the dangling
        # verb as the latter's own subject. The latter is the direct
        # object of "beats", so the fact lands on the former's side.
        self.assertEqual(
            _fact_side(
                "The former beats the latter wins the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "a",
        )
        self.assertEqual(
            _fact_side_detail(
                "The former beats the latter wins the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            ("a", "pronoun"),
        )

    def test_fact_side_direct_object_backward_rule(self):
        # Run 58: the direct-object backward rule (Run 57 limitation
        # (9)) — a pointer immediately after [verb, "the"] is the
        # object of the clause before it, so the verb after it belongs
        # to the earlier subject, not to this pointer. Before this run
        # the whole headline family landed shared-"both"
        # (probe-measured, /tmp/probe_run58_direct_object.py).
        for verb in ("beats", "trounces", "eclipses", "outshines"):
            self.assertEqual(
                _fact_side(
                    f"The former {verb} the latter wins the prize.",
                    "Gemini 4",
                    "Claude Opus",
                ),
                "a",
            )
            self.assertEqual(
                _fact_side(
                    f"The latter {verb} the former wins the prize.",
                    "Gemini 4",
                    "Claude Opus",
                ),
                "b",
            )
        # The dangling verb can be any listed verb, and an adverb or
        # a comma may sit between the object and it.
        self.assertEqual(
            _fact_side("The former beats the latter takes the crown.", "Gemini 4", "Claude Opus"),
            "a",
        )
        self.assertEqual(
            _fact_side("The former beats the latter is faster.", "Gemini 4", "Claude Opus"),
            "a",
        )
        self.assertEqual(
            _fact_side(
                "The former beats the latter clearly wins the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "a",
        )
        self.assertEqual(
            _fact_side(
                "The former beats the latter, wins the prize.", "Gemini 4", "Claude Opus"
            ),
            "a",
        )
        # A parenthetical contrast after the object does not rescue
        # it — the latter is still the object of "beats".
        self.assertEqual(
            _fact_side(
                "The former beats the latter, unlike the former, wins the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "a",
        )
        # Ordinals read the same way (the verbs supply the context).
        self.assertEqual(
            _fact_side("The first beats the second wins the prize.", "Gemini 4", "Claude Opus"),
            "a",
        )
        self.assertEqual(
            _fact_side("The second beats the first wins the prize.", "Gemini 4", "Claude Opus"),
            "b",
        )
        # A noun follower after the object pointer reads as the
        # object too — "the latter model" is what the former beats.
        self.assertEqual(
            _fact_side("The former beats the latter model.", "Gemini 4", "Claude Opus"),
            "a",
        )
        self.assertEqual(
            _fact_side("The former beats the latter model wins.", "Gemini 4", "Claude Opus"),
            "a",
        )
        # No subject pointer at all: the fact is about the guide, not
        # about B — shared, and the semantic pass may still exclude B.
        self.assertEqual(
            _fact_side("The guide beats the latter wins the award.", "Gemini 4", "Claude Opus"),
            "shared",
        )
        self.assertEqual(
            _fact_side_detail(
                "The guide beats the latter wins the award.", "Gemini 4", "Claude Opus"
            ),
            ("shared", "unattributed"),
        )
        # A subordinator before the pointer heads a new clause, so the
        # pointer is that clause's subject — the rule never fires on
        # one (probe-measured, /tmp/probe_run58c_subordinators.py).
        for sub in (
            "that",
            "whether",
            "if",
            "when",
            "while",
            "before",
            "after",
            "because",
            "although",
            "though",
            "unless",
            "until",
            "since",
            "as",
            "whereas",
            "once",
        ):
            self.assertEqual(
                _fact_side(
                    f"The former wins {sub} the latter starts.",
                    "Gemini 4",
                    "Claude Opus",
                ),
                "shared",
                sub,
            )
        self.assertEqual(
            _fact_side("The former said that the latter wins.", "Gemini 4", "Claude Opus"),
            "b",
        )
        self.assertEqual(
            _fact_side("The latter said that the former wins.", "Gemini 4", "Claude Opus"),
            "a",
        )
        self.assertEqual(
            _fact_side("Everyone knows that the latter wins.", "Gemini 4", "Claude Opus"),
            "b",
        )
        self.assertEqual(
            _fact_side("I doubt whether the latter wins.", "Gemini 4", "Claude Opus"),
            "b",
        )
        # A complement-taking verb takes a clause, not a direct object
        # — the pointer after one is that clause's subject, with or
        # without "that" (probe-measured, /tmp/probe_run58b_that.py).
        self.assertEqual(
            _fact_side("Everyone knows the latter wins.", "Gemini 4", "Claude Opus"),
            "b",
        )
        self.assertEqual(
            _fact_side("The guide said the latter wins the award.", "Gemini 4", "Claude Opus"),
            "b",
        )
        self.assertEqual(
            _fact_side("The former said the latter wins.", "Gemini 4", "Claude Opus"),
            "shared",
        )
        self.assertEqual(
            _fact_side("The former claims the latter is faster.", "Gemini 4", "Claude Opus"),
            "shared",
        )
        self.assertEqual(
            _fact_side("The former claims that the latter is faster.", "Gemini 4", "Claude Opus"),
            "shared",
        )
        # A comma right before "the <pointer>" ends the previous
        # clause, so the pointer opens a new one — a sentence-initial
        # discourse adverbial never counts as its verb
        # (probe-measured, /tmp/probe_run58d_discourse.py).
        for lead_in in (
            "Instead,",
            "Meanwhile,",
            "However,",
            "Thus,",
            "Hence,",
            "Perhaps,",
            "Maybe,",
            "Surely,",
            "Certainly,",
            "Indeed,",
            "Anyway,",
            "Finally,",
            "Clearly,",
            "Obviously,",
            "Frankly,",
            "Actually,",
            "Unfortunately,",
        ):
            self.assertEqual(
                _fact_side(f"{lead_in} the former wins.", "Gemini 4", "Claude Opus"),
                "a",
                lead_in,
            )
        self.assertEqual(
            _fact_side("It is cheap, the latter wins.", "Gemini 4", "Claude Opus"),
            "b",
        )
        self.assertEqual(
            _fact_side("The winner, the former, wins.", "Gemini 4", "Claude Opus"),
            "a",
        )
        # Run 59: the residual flips — the word is the signal now, not
        # the comma, so the no-comma form reads its verb too.
        self.assertEqual(
            _fact_side("Instead the former wins.", "Gemini 4", "Claude Opus"),
            "a",
        )
        # The Run 57 controls still hold: a leader joins, a clause
        # boundary cuts, a fronted dative reads its verb.
        self.assertEqual(
            _fact_side(
                "It is cheap, and the latter contrasts with the former.",
                "Gemini 4",
                "Claude Opus",
            ),
            "b",
        )
        self.assertEqual(
            _fact_side("X beats Y. The latter outshines the other.", "Gemini 4", "Claude Opus"),
            "b",
        )
        self.assertEqual(
            _fact_side(
                "The former beats the latter, and with the former comes the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "a",
        )
        self.assertEqual(
            _fact_side(
                "The former beats the latter and the former wins.",
                "Gemini 4",
                "Claude Opus",
            ),
            "a",
        )
        self.assertEqual(
            _fact_side("The former and the latter win the prize.", "Gemini 4", "Claude Opus"),
            "shared",
        )
        # A bare prepositional use reads the same either way — no verb
        # follows the pointer, so the exclusion never matters there.
        self.assertEqual(
            _fact_side("The former wins before the latter.", "Gemini 4", "Claude Opus"),
            "a",
        )
        self.assertEqual(
            _fact_side("The former wins after the latter.", "Gemini 4", "Claude Opus"),
            "a",
        )

    def test_fact_side_no_comma_discourse_adverbial(self):
        # Run 59: Run 58 limitation (9) — the no-comma discourse
        # adverbial stayed shared ("Instead the former wins."):
        # the comma signal rescued it only with the comma. The word
        # is the signal now — a discourse adverbial can never be a
        # verb — so all 41 words in ``_POINTER_DISCOURSE_ADVERBIALS``
        # read their pointer's verb. Probe-measured before the change
        # (/tmp/probe_run59_discourse.py): every headline case shared.
        for lead_in in (
            # the 17 Run 58 lead-ins
            "Instead", "Meanwhile", "However", "Thus", "Hence",
            "Perhaps", "Maybe", "Surely", "Certainly", "Indeed",
            "Anyway", "Finally", "Clearly", "Obviously", "Frankly",
            "Actually", "Unfortunately",
            # conjunctive
            "Therefore", "Moreover", "Furthermore", "Nevertheless",
            "Nonetheless", "Consequently", "Accordingly", "Overall",
            # stance / time
            "Ultimately", "Initially", "Eventually", "Similarly",
            "Likewise", "Conversely", "Notably", "Importantly",
            "Interestingly", "Surprisingly", "Fortunately", "Sadly",
            "Basically", "Essentially", "Generally", "Typically",
        ):
            self.assertEqual(
                _fact_side(
                    f"{lead_in} the former wins.", "Gemini 4", "Claude Opus"
                ),
                "a",
                lead_in,
            )
            self.assertEqual(
                _fact_side(
                    f"{lead_in} the latter wins.", "Gemini 4", "Claude Opus"
                ),
                "b",
                lead_in,
            )
        # Detail pins: the pointer is a subject, not a preceded object.
        self.assertEqual(
            _fact_side_detail(
                "Instead the former wins.", "Gemini 4", "Claude Opus"
            ),
            ("a", "pronoun"),
        )
        self.assertEqual(
            _fact_side_detail(
                "Therefore the latter wins.", "Gemini 4", "Claude Opus"
            ),
            ("b", "pronoun"),
        )
        # The shape rules inherit the exclusion too — an unknown verb
        # after the lead-in still proves the pointer is the subject.
        self.assertEqual(
            _fact_side(
                "Instead the former outshines the other.",
                "Gemini 4",
                "Claude Opus",
            ),
            "a",
        )
        self.assertEqual(
            _fact_side(
                "Therefore the latter eclipses the former.",
                "Gemini 4",
                "Claude Opus",
            ),
            "b",
        )
        self.assertEqual(
            _fact_side(
                "Clearly the former contrasts with the latter.",
                "Gemini 4",
                "Claude Opus",
            ),
            "a",
        )
        # Ordinals: "wins" / "is faster" are comparative, so the
        # ordinal gate opens; "runs" with a non-marker adverbial has
        # no comparative vocabulary at all, so the Run 38 gate holds
        # it shared — "instead" IS a marker, so its "runs" case lands.
        self.assertEqual(
            _fact_side("Instead the first wins.", "Gemini 4", "Claude Opus"),
            "a",
        )
        self.assertEqual(
            _fact_side("Therefore the second wins.", "Gemini 4", "Claude Opus"),
            "b",
        )
        self.assertEqual(
            _fact_side(
                "Therefore the second is faster.", "Gemini 4", "Claude Opus"
            ),
            "b",
        )
        self.assertEqual(
            _fact_side("Instead the first runs.", "Gemini 4", "Claude Opus"),
            "a",
        )
        self.assertEqual(
            _fact_side("Therefore the second runs.", "Gemini 4", "Claude Opus"),
            "shared",
        )
        self.assertEqual(
            _fact_side("Moreover the first runs.", "Gemini 4", "Claude Opus"),
            "shared",
        )
        self.assertEqual(
            _fact_side("Clearly the second runs.", "Gemini 4", "Claude Opus"),
            "shared",
        )
        # A two-clause fact reads both its subjects now — the
        # mid-sentence adverbial no longer hides the second one.
        self.assertEqual(
            _fact_side(
                "The former wins, instead the latter fails.",
                "Gemini 4",
                "Claude Opus",
            ),
            "shared",
        )
        self.assertEqual(
            _fact_side_detail(
                "The former wins, instead the latter fails.",
                "Gemini 4",
                "Claude Opus",
            ),
            ("shared", "both"),
        )
        self.assertEqual(
            _fact_side(
                "The former is slow, therefore the latter wins.",
                "Gemini 4",
                "Claude Opus",
            ),
            "shared",
        )
        # An unattributed first clause does not stop the second:
        self.assertEqual(
            _fact_side(
                "It is cheap, instead the latter wins.",
                "Gemini 4",
                "Claude Opus",
            ),
            "b",
        )
        # A complement-taking verb still takes its clause, adverbial
        # or not — the pointer after one is that clause's subject.
        self.assertEqual(
            _fact_side(
                "The guide said instead the latter wins.",
                "Gemini 4",
                "Claude Opus",
            ),
            "b",
        )
        self.assertEqual(
            _fact_side(
                "Everyone knows instead the latter wins.",
                "Gemini 4",
                "Claude Opus",
            ),
            "b",
        )
        # Adversarial: a discourse word between a verb and its object
        # is ungrammatical English — the garbled two-claim reading
        # goes shared (safe direction), the rest are unchanged.
        self.assertEqual(
            _fact_side(
                "The former beats instead the latter wins the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "shared",
        )
        self.assertEqual(
            _fact_side_detail(
                "The former beats instead the latter wins the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            ("shared", "both"),
        )
        self.assertEqual(
            _fact_side(
                "The former gave instead the latter the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "a",
        )
        self.assertEqual(
            _fact_side(
                "The guide beat finally the latter in the race.",
                "Gemini 4",
                "Claude Opus",
            ),
            "shared",
        )
        self.assertEqual(
            _fact_side(
                "The former praised clearly the latter in public.",
                "Gemini 4",
                "Claude Opus",
            ),
            "a",
        )
        # The Run 58 controls still hold: a genuine object, a
        # complement verb, a subordinator, and the comma form.
        self.assertEqual(
            _fact_side(
                "The former beats the latter wins the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "a",
        )
        self.assertEqual(
            _fact_side(
                "The guide beats the latter wins the award.",
                "Gemini 4",
                "Claude Opus",
            ),
            "shared",
        )
        self.assertEqual(
            _fact_side(
                "The former said that the latter wins.",
                "Gemini 4",
                "Claude Opus",
            ),
            "b",
        )
        self.assertEqual(
            _fact_side(
                "The former wins before the latter starts.",
                "Gemini 4",
                "Claude Opus",
            ),
            "shared",
        )
        self.assertEqual(
            _fact_side("Instead, the former wins.", "Gemini 4", "Claude Opus"),
            "a",
        )
        self.assertEqual(
            _fact_side("Meanwhile, the latter wins.", "Gemini 4", "Claude Opus"),
            "b",
        )

    def test_fact_side_multi_word_discourse_marker(self):
        # Run 60: Run 59 limitation (9) — a multi-word discourse
        # marker stayed shared ("In fact the former wins."): the
        # single-word set cannot cover a phrase, and the phrase's
        # last word ("fact" is a noun, "turn"/"end"/"run"/"return"
        # are verbs) read as the verb before "the <pointer>". The
        # phrase is the signal now — a discourse marker can never
        # be a verb — so all 63 phrases in
        # ``_POINTER_DISCOURSE_MARKERS`` read their pointer's verb.
        # Probe-measured before the change
        # (/tmp/probe_run60_markers.py): every headline case shared.
        markers = (
            "in fact", "in other words", "in addition", "in conclusion",
            "in summary", "in short", "in brief", "in essence",
            "in practice", "in theory", "in reality", "in truth",
            "in effect", "in turn", "in comparison", "by comparison",
            "in response", "in return", "in exchange", "in the end",
            "in the long run", "in the short term", "in the long term",
            "in general", "in particular", "in any case", "in any event",
            "in the meantime", "in the first place", "in the second place",
            "in the main", "in the final analysis", "in the first instance",
            "on the other hand", "on the contrary", "on balance",
            "on average", "on the whole", "on reflection",
            "at the same time", "at last", "at least", "at most",
            "at best", "at worst", "by the way", "by the same token",
            "for example", "for instance", "for starters", "for one thing",
            "as a result", "as a matter of fact", "as it happens",
            "as it turns out", "as a rule", "to be fair", "to be honest",
            "to be sure", "to be frank", "all in all", "after all",
            "above all",
        )
        # The test pins the exact list — the set must not drift
        # from it silently.
        self.assertEqual(len(markers), len(_POINTER_DISCOURSE_MARKERS))
        self.assertEqual(
            set(tuple(m.split()) for m in markers), set(_POINTER_DISCOURSE_MARKERS)
        )
        for marker in markers:
            lead_in = marker[0].upper() + marker[1:]
            self.assertEqual(
                _fact_side(
                    f"{lead_in} the former wins.", "Gemini 4", "Claude Opus"
                ),
                "a",
                marker,
            )
            self.assertEqual(
                _fact_side(
                    f"{lead_in} the latter wins.", "Gemini 4", "Claude Opus"
                ),
                "b",
                marker,
            )
        # "in contrast" / "by contrast" are not in the set — their
        # last word is already a preceder — but the two-word
        # preceder lookback read it as the contrast phrase, so they
        # need the lookback exclusion instead. "at first" needs
        # neither: "first" is already a pointer word.
        for lead_in in ("In contrast", "By contrast", "At first"):
            self.assertEqual(
                _fact_side(
                    f"{lead_in} the former wins.", "Gemini 4", "Claude Opus"
                ),
                "a",
                lead_in,
            )
            self.assertEqual(
                _fact_side(
                    f"{lead_in} the latter wins.", "Gemini 4", "Claude Opus"
                ),
                "b",
                lead_in,
            )
        # Detail pins: the pointer is a subject, not a preceded object.
        self.assertEqual(
            _fact_side_detail(
                "In fact the former wins.", "Gemini 4", "Claude Opus"
            ),
            ("a", "pronoun"),
        )
        self.assertEqual(
            _fact_side_detail(
                "In contrast the latter wins.", "Gemini 4", "Claude Opus"
            ),
            ("b", "pronoun"),
        )
        self.assertEqual(
            _fact_side_detail(
                "On the other hand the former wins.", "Gemini 4", "Claude Opus"
            ),
            ("a", "pronoun"),
        )
        # The shape rules inherit the exclusion too — an unknown verb
        # after the marker still proves the pointer is the subject.
        self.assertEqual(
            _fact_side(
                "In fact the former outshines the other.",
                "Gemini 4",
                "Claude Opus",
            ),
            "a",
        )
        self.assertEqual(
            _fact_side(
                "In contrast the latter contrasts with the former.",
                "Gemini 4",
                "Claude Opus",
            ),
            "b",
        )
        self.assertEqual(
            _fact_side(
                "On the other hand the former eclipses the latter.",
                "Gemini 4",
                "Claude Opus",
            ),
            "a",
        )
        # Ordinals: "wins" / "is faster" are comparative, so the
        # ordinal gate opens; "runs" with a non-marker phrase has no
        # comparative vocabulary at all, so the Run 38 gate holds it
        # shared — but "contrast" / "comparison" / "least" / "most" /
        # "best" / "worst" ARE markers, so their "runs" cases land.
        for lead_in in (
            "In fact", "In the end", "On the other hand", "For example",
            "As a result", "In turn", "In general", "After all",
        ):
            self.assertEqual(
                _fact_side(
                    f"{lead_in} the first wins.", "Gemini 4", "Claude Opus"
                ),
                "a",
                lead_in,
            )
            self.assertEqual(
                _fact_side(
                    f"{lead_in} the second wins.", "Gemini 4", "Claude Opus"
                ),
                "b",
                lead_in,
            )
            self.assertEqual(
                _fact_side(
                    f"{lead_in} the second is faster.", "Gemini 4", "Claude Opus"
                ),
                "b",
                lead_in,
            )
            self.assertEqual(
                _fact_side(
                    f"{lead_in} the first runs.", "Gemini 4", "Claude Opus"
                ),
                "shared",
                lead_in,
            )
            self.assertEqual(
                _fact_side(
                    f"{lead_in} the second runs.", "Gemini 4", "Claude Opus"
                ),
                "shared",
                lead_in,
            )
        for lead_in in (
            "In contrast", "By contrast", "In comparison", "By comparison",
            "At least", "At most", "At best", "At worst",
        ):
            self.assertEqual(
                _fact_side(
                    f"{lead_in} the first runs.", "Gemini 4", "Claude Opus"
                ),
                "a",
                lead_in,
            )
            self.assertEqual(
                _fact_side(
                    f"{lead_in} the second runs.", "Gemini 4", "Claude Opus"
                ),
                "b",
                lead_in,
            )
        # A two-clause fact reads both its subjects now — the
        # mid-sentence marker no longer hides the second one. Before
        # this run both of these landed on the wrong single side
        # (probe-measured: A and A).
        self.assertEqual(
            _fact_side(
                "The former wins, in fact the latter fails.",
                "Gemini 4",
                "Claude Opus",
            ),
            "shared",
        )
        self.assertEqual(
            _fact_side_detail(
                "The former wins, in fact the latter fails.",
                "Gemini 4",
                "Claude Opus",
            ),
            ("shared", "both"),
        )
        self.assertEqual(
            _fact_side(
                "The former won at the same time the latter failed.",
                "Gemini 4",
                "Claude Opus",
            ),
            "shared",
        )
        self.assertEqual(
            _fact_side(
                "In fact the former wins, the latter fails.",
                "Gemini 4",
                "Claude Opus",
            ),
            "shared",
        )
        self.assertEqual(
            _fact_side(
                "In contrast the former wins, the latter fails.",
                "Gemini 4",
                "Claude Opus",
            ),
            "shared",
        )
        self.assertEqual(
            _fact_side(
                "The former wins, by contrast the latter fails.",
                "Gemini 4",
                "Claude Opus",
            ),
            "shared",
        )
        # An unattributed first clause does not stop the second:
        self.assertEqual(
            _fact_side(
                "It is cheap, in fact the latter wins.",
                "Gemini 4",
                "Claude Opus",
            ),
            "b",
        )
        # A complement-taking verb still takes its clause, marker
        # or not — the pointer after one is that clause's subject.
        self.assertEqual(
            _fact_side(
                "The guide said in fact the latter wins.",
                "Gemini 4",
                "Claude Opus",
            ),
            "b",
        )
        self.assertEqual(
            _fact_side(
                "The guide said on the other hand the latter wins.",
                "Gemini 4",
                "Claude Opus",
            ),
            "b",
        )
        self.assertEqual(
            _fact_side(
                "Everyone knows in contrast the latter wins.",
                "Gemini 4",
                "Claude Opus",
            ),
            "b",
        )
        # Adversarial: a discourse marker between a verb and its
        # object is ungrammatical English. When the earlier subject
        # has a verb of its own, both subjects read it and the fact
        # goes shared (safe direction, the Run 59 way); when it has
        # none, the pointer's claim stands alone — "The former in
        # fact the latter wins the prize." is B because the former
        # reads nothing ("in" is no verb), while "The former gave
        # in fact the latter the prize." is A because the latter
        # reads nothing after the marker.
        self.assertEqual(
            _fact_side(
                "The former beats in fact the latter wins the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "shared",
        )
        self.assertEqual(
            _fact_side_detail(
                "The former beats in fact the latter wins the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            ("shared", "both"),
        )
        self.assertEqual(
            _fact_side(
                "The former beat at least the latter wins the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "shared",
        )
        self.assertEqual(
            _fact_side(
                "The former in fact the latter wins the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "b",
        )
        self.assertEqual(
            _fact_side(
                "The former gave in fact the latter the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "a",
        )
        # The non-idiomatic "put in effect" collision, pinned: both
        # pointers read a verb ("put" for the former, "plan" for
        # the latter), so the garbled fact goes shared — the safe
        # direction for input that is not real English ("put into
        # effect" is the idiom).
        self.assertEqual(
            _fact_side(
                "The former put in effect the latter plan and won.",
                "Gemini 4",
                "Claude Opus",
            ),
            "shared",
        )
        # A marker inside a parenthetical: the verb after it belongs
        # to the nearest subject, so this garden-path fact is B.
        self.assertEqual(
            _fact_side(
                "The former, in fact the latter, wins the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "b",
        )
        # The Run 59 / Run 58 controls still hold: a genuine object,
        # a complement verb, a subordinator, the comma form, and the
        # contrast phrases with "to" / "with" — which are NOT
        # discourse markers and still read the pointer as an object.
        self.assertEqual(
            _fact_side(
                "The former beats the latter wins the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "a",
        )
        self.assertEqual(
            _fact_side(
                "The guide beats the latter wins the award.",
                "Gemini 4",
                "Claude Opus",
            ),
            "shared",
        )
        self.assertEqual(
            _fact_side(
                "The former said that the latter wins.",
                "Gemini 4",
                "Claude Opus",
            ),
            "b",
        )
        self.assertEqual(
            _fact_side(
                "The former wins before the latter starts.",
                "Gemini 4",
                "Claude Opus",
            ),
            "shared",
        )
        self.assertEqual(
            _fact_side("In fact, the former wins.", "Gemini 4", "Claude Opus"),
            "a",
        )
        self.assertEqual(
            _fact_side("For example, the latter wins.", "Gemini 4", "Claude Opus"),
            "b",
        )
        self.assertEqual(
            _fact_side(
                "The former in contrast to the latter wins.",
                "Gemini 4",
                "Claude Opus",
            ),
            "a",
        )
        self.assertEqual(
            _fact_side(
                "The latter in contrast with the former wins.",
                "Gemini 4",
                "Claude Opus",
            ),
            "b",
        )
        self.assertEqual(
            _fact_side(
                "In contrast to the former, the latter wins.",
                "Gemini 4",
                "Claude Opus",
            ),
            "b",
        )
        self.assertEqual(
            _fact_side(
                "The former in comparison to the latter wins.",
                "Gemini 4",
                "Claude Opus",
            ),
            "a",
        )
        # The tail match only fires at the tail: a marker in the
        # middle of the clause never rescues a genuine object.
        self.assertEqual(
            _fact_side(
                "The former, in the end, gave the prize to the latter.",
                "Gemini 4",
                "Claude Opus",
            ),
            "shared",
        )
        self.assertEqual(
            _fact_side(
                "In place of the former, the latter wins.",
                "Gemini 4",
                "Claude Opus",
            ),
            "b",
        )
        self.assertEqual(
            _fact_side(
                "The former in place of the latter wins.",
                "Gemini 4",
                "Claude Opus",
            ),
            "a",
        )

    def test_fact_side_fronted_dative_comma_lead_in(self):
        # Run 54, second half: Run 53 limitation (9) — a fronted
        # dative behind a prepositional lead-in stayed shared:
        # "In the end, to the latter belongs the prize." A comma or
        # semicolon right before "to" ends the previous clause, so
        # the "to" heads a new one and the pointer reads its verb.
        # The probe measured both shared before the change
        # (/tmp/probe_run54_with.py, /tmp/probe_run54b.py).
        for lead_in in (
            "In the end,",
            "At the end of the day,",
            "After the break,",
            "In the end;",
            "Finally,",
        ):
            self.assertEqual(
                _fact_side(
                    f"{lead_in} to the latter belongs the prize.",
                    "Gemini 4",
                    "Claude Opus",
                ),
                "b",
            )
            self.assertEqual(
                _fact_side(
                    f"{lead_in} to the former belongs the prize.",
                    "Gemini 4",
                    "Claude Opus",
                ),
                "a",
            )
        self.assertEqual(
            _fact_side_detail(
                "In the end, to the latter belongs the prize.", "Gemini 4", "Claude Opus"
            ),
            ("b", "pronoun"),
        )
        # Ordinals: "belong" is already a marker (Run 53), so the
        # ordinal dative behind a lead-in lands too.
        self.assertEqual(
            _fact_side(
                "In the end, to the second belongs the prize.", "Gemini 4", "Claude Opus"
            ),
            "b",
        )
        self.assertEqual(
            _fact_side(
                "In the end, to the first belongs the prize.", "Gemini 4", "Claude Opus"
            ),
            "a",
        )
        # A two-clause fact reads both its subjects — shared-"both",
        # the Run 53 way:
        self.assertEqual(
            _fact_side(
                "The former wins, to the latter belongs the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "shared",
        )
        self.assertEqual(
            _fact_side_detail(
                "The former wins, to the latter belongs the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            ("shared", "both"),
        )
        # An unattributed first clause does not stop the dative:
        self.assertEqual(
            _fact_side(
                "It is cheap, to the latter belongs the prize.", "Gemini 4", "Claude Opus"
            ),
            "b",
        )
        # The guard only fires on punctuation immediately before
        # "to": a comma elsewhere in the sentence never rescues a
        # genuine object — and a comma after the object is not
        # before "to" either.
        self.assertEqual(
            _fact_side(
                "The former gave the prize to the latter, in the end.",
                "Gemini 4",
                "Claude Opus",
            ),
            "a",
        )
        self.assertEqual(
            _fact_side(
                "The former gives the prize to the latter.", "Gemini 4", "Claude Opus"
            ),
            "a",
        )
        # A lead-in before the SUBJECT buries its verb instead: the
        # former's follower is "in", not "gave", so no subject is
        # recovered at all — shared, the same before this run
        # (probe-verified via git stash: pre-change also shared).
        self.assertEqual(
            _fact_side(
                "The former, in the end, gave the prize to the latter.",
                "Gemini 4",
                "Claude Opus",
            ),
            "shared",
        )
        # A dislocated object with a comma before "to" still lands
        # on the giver: the fall-through finds no verb after the
        # pointer, so the fact attributes on the former alone.
        self.assertEqual(
            _fact_side(
                "The former gave the prize, to the latter.", "Gemini 4", "Claude Opus"
            ),
            "a",
        )
        # Residual edge, pinned shared: a lead-in with no comma at
        # all is not a clause boundary the guard can see.
        self.assertEqual(
            _fact_side(
                "In the end to the latter belongs the prize.", "Gemini 4", "Claude Opus"
            ),
            "shared",
        )
        # Run 55: a colon joins the comma/semicolon as a clause
        # boundary before "to" — "Note: to the latter belongs the
        # prize." The probe measured all of these shared before the
        # change (/tmp/probe_run55_residual.py).
        for lead_in in (
            "Note:",
            "In the end:",
            "One thing is clear:",
            "The winner:",
        ):
            self.assertEqual(
                _fact_side(
                    f"{lead_in} to the latter belongs the prize.",
                    "Gemini 4",
                    "Claude Opus",
                ),
                "b",
            )
            self.assertEqual(
                _fact_side(
                    f"{lead_in} to the former belongs the prize.",
                    "Gemini 4",
                    "Claude Opus",
                ),
                "a",
            )
        self.assertEqual(
            _fact_side(
                "Note: to the second belongs the prize.", "Gemini 4", "Claude Opus"
            ),
            "b",
        )
        self.assertEqual(
            _fact_side(
                "Note: to the first belongs the prize.", "Gemini 4", "Claude Opus"
            ),
            "a",
        )
        # A time is not a clause boundary — the colon must sit
        # immediately before "to", with only whitespace between.
        self.assertEqual(
            _fact_side(
                "At 10:30 to the latter belongs the prize.", "Gemini 4", "Claude Opus"
            ),
            "shared",
        )

    def test_fact_side_pointer_unknown_verb_structural_object(self):
        # Run 41: Run 40 limitation (9) — a verb the list does not know
        # ("The latter outshines the other.") failed closed to shared.
        # Now the sentence's shape carries it: the word after the
        # pointer takes "the other" / a pointer as its object, so the
        # pointer is the subject of a comparison between the two sides,
        # whatever the verb is. The headline case from the limitation:
        self.assertEqual(
            _fact_side("The latter outshines the other.", "Gemini 4", "Claude Opus"), "b"
        )
        self.assertEqual(
            _fact_side_detail("The latter outshines the other.", "Gemini 4", "Claude Opus"),
            ("b", "pronoun"),
        )
        # The same shape the other way round, and with the other
        # pointer as the object instead of "the other".
        self.assertEqual(
            _fact_side("The former trounces the latter.", "Gemini 4", "Claude Opus"), "a"
        )
        self.assertEqual(
            _fact_side("The latter eclipses the former.", "Gemini 4", "Claude Opus"), "b"
        )
        self.assertEqual(
            _fact_side("The former outshines the others.", "Gemini 4", "Claude Opus"), "a"
        )
        # Run 42: the headline case from Run 41's limitation — an
        # adverb between pointer and verb no longer fails closed. The
        # skip reads the follower after the adverb, so the shape rule
        # (or the verb list) still fires.
        self.assertEqual(
            _fact_side("The latter clearly outshines the other.", "Gemini 4", "Claude Opus"),
            "b",
        )
        self.assertEqual(
            _fact_side_detail("The latter clearly outshines the other.", "Gemini 4", "Claude Opus"),
            ("b", "pronoun"),
        )
        self.assertEqual(
            _fact_side("The former really is faster.", "Gemini 4", "Claude Opus"), "a"
        )
        self.assertEqual(
            _fact_side("The latter simply writes careful code.", "Gemini 4", "Claude Opus"),
            "b",
        )
        self.assertEqual(
            _fact_side("The latter very clearly outshines the other.", "Gemini 4", "Claude Opus"),
            "b",
        )
        # The leak controls still hold with adverbs in the sentence:
        # the role noun / step is the first word after the pointer, so
        # the skip never gets a chance to look past it.
        self.assertEqual(
            _fact_side("The former employee clearly left the other office.", "Gemini 4", "Claude Opus"),
            "shared",
        )
        self.assertEqual(
            _fact_side("The first step clearly needs more time.", "Gemini 4", "Claude Opus"),
            "shared",
        )
        # The Run 39 leak controls still hold: the shape needs the
        # object right after the verb slot, so a role noun is still not
        # a pointer even when "the other" appears later in the fact.
        self.assertEqual(
            _fact_side("The former employee left the other office.", "Gemini 4", "Claude Opus"),
            "shared",
        )
        self.assertEqual(
            _fact_side_detail(
                "The former employee left the other office.", "Gemini 4", "Claude Opus"
            ),
            ("shared", "unattributed"),
        )
        # Run 43: the headline case from Run 42's limitation — an
        # adverb the curated list does not know ("unambiguously") no
        # longer fails closed. The "-ly" fallback reads the follower
        # after it, so the shape rule (or the verb list) still fires.
        self.assertEqual(
            _fact_side("The latter unambiguously outshines the other.", "Gemini 4", "Claude Opus"),
            "b",
        )
        self.assertEqual(
            _fact_side_detail("The latter unambiguously outshines the other.", "Gemini 4", "Claude Opus"),
            ("b", "pronoun"),
        )
        self.assertEqual(
            _fact_side("The former undeniably is faster.", "Gemini 4", "Claude Opus"), "a"
        )
        self.assertEqual(
            _fact_side("The latter decisively writes careful code.", "Gemini 4", "Claude Opus"),
            "b",
        )
        # The fallback never fires on a "-ly" noun, adjective or name:
        # the pointer stays unread and the fact stays shared.
        self.assertEqual(
            _fact_side("The former family left the other house.", "Gemini 4", "Claude Opus"),
            "shared",
        )
        self.assertEqual(
            _fact_side("The former daily routine is faster.", "Gemini 4", "Claude Opus"),
            "shared",
        )
        self.assertEqual(
            _fact_side("The latter Kelly outshines the other.", "Gemini 4", "Claude Opus"),
            "shared",
        )
        # An adverb between pointer and verb still fails closed — the
        # shape is only checked on the first word after the pointer
        # (pinned limitation, not a bug to fix by widening the rule).
        self.assertEqual(
            _fact_side("The latter really very clearly outshines the other.", "Gemini 4", "Claude Opus"),
            "shared",
        )
        # And the old controls are untouched: a step, a role, and an
        # object pointer alone are still shared.
        self.assertEqual(
            _fact_side("The first step needs more time.", "Gemini 4", "Claude Opus"), "shared"
        )
        self.assertEqual(
            _fact_side("The former CEO praised the tool.", "Gemini 4", "Claude Opus"), "shared"
        )
        self.assertEqual(
            _fact_side("It is cheap, unlike the latter.", "Gemini 4", "Claude Opus"), "shared"
        )
        # Run 44: the headline case from Run 43's limitation — a
        # non-"-ly" adverb the curated list did not know ("outright")
        # no longer fails closed. The skip reads the follower after
        # it, so the shape rule (or the verb list) still fires.
        self.assertEqual(
            _fact_side("The latter outright outshines the other.", "Gemini 4", "Claude Opus"),
            "b",
        )
        self.assertEqual(
            _fact_side_detail("The latter outright outshines the other.", "Gemini 4", "Claude Opus"),
            ("b", "pronoun"),
        )
        self.assertEqual(
            _fact_side("The former downright dominates the other.", "Gemini 4", "Claude Opus"),
            "a",
        )
        self.assertEqual(
            _fact_side("The former already is faster.", "Gemini 4", "Claude Opus"), "a"
        )
        self.assertEqual(
            _fact_side("The latter maybe writes careful code.", "Gemini 4", "Claude Opus"),
            "b",
        )
        self.assertEqual(
            _fact_side("The latter rather outshines the other.", "Gemini 4", "Claude Opus"),
            "b",
        )
        self.assertEqual(
            _fact_side("The former however wins the race.", "Gemini 4", "Claude Opus"), "a"
        )
        # "rather than" / "instead of" contrasts: before Run 44 the
        # first pointer read nothing and the second misread the verb
        # as its own subject, landing the fact on the WRONG side
        # ("b" for the former's win, "a" for the latter's). Run 44
        # made both pointers fire, so the fact landed shared; Run 45
        # recovers the true subject — the kind check now looks
        # backward for a preceder before reading the verb, so the
        # contrast object is an object, and one subject pointer
        # attributes even with an object pointer present.
        self.assertEqual(
            _fact_side("The former rather than the latter wins.", "Gemini 4", "Claude Opus"),
            "a",
        )
        self.assertEqual(
            _fact_side_detail(
                "The former rather than the latter wins.", "Gemini 4", "Claude Opus"
            ),
            ("a", "pronoun"),
        )
        self.assertEqual(
            _fact_side("The latter instead of the former wins.", "Gemini 4", "Claude Opus"),
            "b",
        )
        self.assertEqual(
            _fact_side_detail(
                "The latter instead of the former wins.", "Gemini 4", "Claude Opus"
            ),
            ("b", "pronoun"),
        )
        # Words deliberately left out of the list still fail closed:
        # "well" is a noun, "so-called" is a modifier before a role,
        # "fast" is an adjective before a listed noun, "back" heads
        # "back end" — none of them is the pointer's follower.
        self.assertEqual(
            _fact_side("The latter well runs dry.", "Gemini 4", "Claude Opus"), "shared"
        )
        self.assertEqual(
            _fact_side("The former so-called CEO praised the tool.", "Gemini 4", "Claude Opus"),
            "shared",
        )
        self.assertEqual(
            _fact_side("The former fast service wins.", "Gemini 4", "Claude Opus"), "shared"
        )
        self.assertEqual(
            _fact_side("The former back end runs faster.", "Gemini 4", "Claude Opus"),
            "shared",
        )

    def test_skip_pointer_adverbs_unknown_ly_fallback(self):
        # Run 43: an adverb the curated list does not know still
        # counts when it looks like one — ends in "-ly", not a known
        # "-ly" non-adverb, and not a known verb or noun. The fallback
        # shares the cap of two with the curated list.
        self.assertEqual(
            _skip_pointer_adverbs(["unambiguously", "outshines", "the", "other"]),
            ["outshines", "the", "other"],
        )
        for word in (
            "undeniably", "decisively", "overwhelmingly", "resoundingly",
            "unquestionably", "handsomely", "inarguably", "evidently",
        ):
            self.assertEqual(
                _skip_pointer_adverbs([word, "is", "faster"]), ["is", "faster"], word
            )
        # A known adverb and an unknown one mix, in either order, and
        # still count as two skips at most.
        self.assertEqual(
            _skip_pointer_adverbs(["very", "unambiguously", "outshines"]),
            ["outshines"],
        )
        self.assertEqual(
            _skip_pointer_adverbs(["unambiguously", "very", "clearly", "outshines"]),
            ["clearly", "outshines"],
        )
        # A "-ly" noun, adjective or name is never skipped — it is the
        # pointer's follower, not an adverb (Run 42's counterexample).
        for word in (
            "family", "daily", "weekly", "monthly", "yearly", "early",
            "friendly", "lovely", "lonely", "ugly", "ally", "valley",
            "kelly", "billy", "shelly", "emily",
        ):
            self.assertEqual(
                _skip_pointer_adverbs([word, "is", "faster"]),
                [word, "is", "faster"],
                word,
            )
        # Words that are adverbs in the verb slot are skipped even
        # though they are not "-ly" adverbs of manner ("only", "likely"
        # are deliberately not in the exclusion set).
        self.assertEqual(_skip_pointer_adverbs(["only", "wins"]), ["wins"])
        self.assertEqual(_skip_pointer_adverbs(["likely", "wins"]), ["wins"])
        # A known verb ending in "-ly" is never skipped: "rely" is in
        # the verb list, so the verb check must still read it.
        self.assertEqual(
            _skip_pointer_adverbs(["rely", "on", "caching"]), ["rely", "on", "caching"]
        )
        # Too short to be a "-ly" adverb, and a non-"-ly" unknown word
        # both fail closed — the fallback is a suffix heuristic, not a
        # licence to skip anything.
        self.assertEqual(_skip_pointer_adverbs(["fly", "south"]), ["fly", "south"])
        self.assertEqual(
            _skip_pointer_adverbs(["banana", "outshines", "the", "other"]),
            ["banana", "outshines", "the", "other"],
        )
        # The input list is never mutated.
        words = ["unambiguously", "is", "faster"]
        _skip_pointer_adverbs(words)
        self.assertEqual(words, ["unambiguously", "is", "faster"])
        # The helper itself, directly.
        self.assertTrue(_is_unknown_pointer_adverb("unambiguously"))
        self.assertFalse(_is_unknown_pointer_adverb("family"))
        self.assertFalse(_is_unknown_pointer_adverb("rely"))
        self.assertFalse(_is_unknown_pointer_adverb("fly"))
        self.assertFalse(_is_unknown_pointer_adverb("banana"))
        self.assertFalse(_is_unknown_pointer_adverb("clearly"))

    def test_skip_pointer_adverbs_non_ly_curated(self):
        # Run 44: adverbs the curated list did not know AND that do not
        # end in "-ly" — the Run 43 fallback never fired on them, so
        # "The latter outright outshines the other." failed closed at
        # level 2. They are in the list now, so the skip reads the
        # follower after them.
        for word in (
            "outright", "downright", "rather", "pretty", "ever", "yet",
            "already", "once", "twice", "again", "instead", "better",
            "best", "maybe", "perhaps", "sure", "thus", "hence",
            "however", "meanwhile", "doubtless",
        ):
            self.assertEqual(
                _skip_pointer_adverbs([word, "is", "faster"]), ["is", "faster"], word
            )
        # A new adverb mixes with a curated one and with an unknown
        # "-ly" one, up to the cap of two, in either order.
        self.assertEqual(
            _skip_pointer_adverbs(["outright", "clearly", "outshines"]),
            ["outshines"],
        )
        self.assertEqual(
            _skip_pointer_adverbs(["clearly", "outright", "outshines"]),
            ["outshines"],
        )
        self.assertEqual(
            _skip_pointer_adverbs(["outright", "unambiguously", "outshines"]),
            ["outshines"],
        )
        self.assertEqual(
            _skip_pointer_adverbs(["outright", "very", "clearly", "outshines"]),
            ["clearly", "outshines"],
        )
        # Words deliberately NOT in the list are never skipped: "well"
        # is a noun, "so" heads "so-called", "fast"/"hard"/"clean"/
        # "straight"/"direct" are adjectives before a listed noun,
        # "back" heads "back end", "way" is a noun, "forthright"/
        # "upright"/"real" are adjectives, "worse"/"more" do not sit
        # before a verb in this slot.
        for word in (
            "well", "so", "fast", "hard", "clean", "straight",
            "direct", "back", "way", "forthright", "upright", "real",
            "worse", "more",
        ):
            self.assertEqual(
                _skip_pointer_adverbs([word, "wins"]), [word, "wins"], word
            )

    def test_skip_pointer_adverbs_ly_given_names(self):
        # Run 46: Run 45 limitation (9) — a "-ly" given name the
        # exclusion set did not know ("The latter Kimberly outshines
        # the other.") was skipped as an adverb, so the shape rule
        # read "outshines" as the pointer's verb and attributed the
        # fact to the wrong side. The set now holds the common given
        # names ending directly in "-ly", so each is the pointer's
        # follower — never skipped — and the fact stays shared.
        for name in (
            "kimberly", "beverly", "lily", "carly", "dolly", "nelly",
            "tilly", "milly", "wally", "gilly", "jilly", "everly",
        ):
            self.assertEqual(
                _skip_pointer_adverbs([name, "outshines", "the", "other"]),
                [name, "outshines", "the", "other"],
                name,
            )
            self.assertFalse(_is_unknown_pointer_adverb(name), name)
            self.assertEqual(
                _fact_side(f"The latter {name.capitalize()} outshines the other.",
                           "Gemini 4", "Claude Opus"),
                "shared",
                name,
            )
        # The note's example spelling was never broken: "Kimberley"
        # ends in "-ley", not "-ly", so the fallback never fired on
        # it — and neither did it on any other "-ley" name ("Ashley",
        # "Wesley", "Stanley", "Bradley", "Harley", "Finley",
        # "Riley", "Shirley", "Kingsley", "Bailey", "Hailey",
        # "Lesley"). Those stay shared without an entry, pinned here
        # so a later "fix" does not add dead entries for them.
        for name in (
            "kimberley", "ashley", "wesley", "stanley", "bradley",
            "harley", "marley", "finley", "riley", "shirley",
            "charley", "kingsley", "bailey", "hailey", "hayley",
            "lesley",
        ):
            self.assertFalse(_is_unknown_pointer_adverb(name), name)
            self.assertEqual(
                _fact_side(f"The latter {name.capitalize()} outshines the other.",
                           "Gemini 4", "Claude Opus"),
                "shared",
                name,
            )
        # And a real "-ly" adverb still skips — the set only guards
        # names, it does not blunt the fallback.
        self.assertEqual(
            _skip_pointer_adverbs(["unambiguously", "outshines", "the", "other"]),
            ["outshines", "the", "other"],
        )

    def test_pointer_use_kind_units(self):
        # The kind is what level 2 decides on: "verb" (the pointer is
        # the subject), "noun" (a side-naming noun follows), "preceded"
        # (the object of a comparison), "" (not a pointer at a side).
        def kind(fact, word):
            m = re.search(r"\bthe\s+" + word + r"\b", fact.lower())
            self.assertIsNotNone(m, fact)
            return _pointer_use_kind(fact.lower(), m)

        self.assertEqual(kind("The former is faster.", "former"), "verb")
        self.assertEqual(kind("The latter writes careful code.", "latter"), "verb")
        self.assertEqual(kind("The second costs less.", "second"), "verb")
        self.assertEqual(kind("The latter outperformed the first.", "latter"), "verb")
        self.assertEqual(kind("The former won the benchmark.", "former"), "verb")
        # Run 41: a verb the list does not know still counts when the
        # sentence's shape proves the pointer is the subject — the word
        # after the pointer takes "the other" / a pointer as its
        # object, and that object can only be the compared-against
        # side. "outshines"/"trounces"/"eclipses" are not in the verb
        # list; the shape carries them.
        self.assertEqual(kind("The latter outshines the other.", "latter"), "verb")
        self.assertEqual(kind("The former trounces the latter.", "former"), "verb")
        self.assertEqual(kind("The latter eclipses the former.", "latter"), "verb")
        self.assertEqual(kind("The former outshines the others.", "former"), "verb")
        self.assertEqual(kind("The second outclasses the first.", "second"), "verb")
        # The shape needs the object right after the verb slot: a role
        # noun whose own verb is followed by "the other" is still not
        # a pointer ("employee" is the follower, not the verb).
        self.assertEqual(kind("The former employee left the other office.", "former"), "")
        # Run 42: up to two adverbs between pointer and follower are
        # skipped before the follower is read — a known verb, a stem
        # verb, an unknown verb via the shape, and a side-naming noun
        # all fire through the adverb(s).
        self.assertEqual(kind("The latter clearly outshines the other.", "latter"), "verb")
        self.assertEqual(kind("The former really is faster.", "former"), "verb")
        self.assertEqual(kind("The latter simply writes careful code.", "latter"), "verb")
        self.assertEqual(kind("The latter very clearly outshines the other.", "latter"), "verb")
        self.assertEqual(kind("The second clearly model is safer.", "second"), "noun")
        # The skip works on both sides of a parenthetical contrast.
        self.assertEqual(kind("The latter, unlike the former, clearly is faster.", "latter"), "verb")
        self.assertEqual(kind("The latter clearly, unlike the former, is faster.", "latter"), "verb")
        # Run 43: an adverb the curated list does not know still counts
        # when it looks like one — the "-ly" fallback. A known verb, a
        # stem verb and an unknown verb via the shape all fire through
        # it, and it mixes with a curated adverb up to the cap of two.
        self.assertEqual(kind("The latter unambiguously outshines the other.", "latter"), "verb")
        self.assertEqual(kind("The former undeniably is faster.", "former"), "verb")
        self.assertEqual(kind("The latter decisively writes careful code.", "latter"), "verb")
        self.assertEqual(kind("The former very unambiguously is faster.", "former"), "verb")
        self.assertEqual(kind("The latter unambiguously very clearly outshines the other.", "latter"), "")
        self.assertEqual(kind("The latter really very unambiguously outshines the other.", "latter"), "")
        # The fallback works on both sides of a parenthetical contrast.
        self.assertEqual(kind("The latter, unlike the former, unambiguously is faster.", "latter"), "verb")
        self.assertEqual(kind("The latter unambiguously, unlike the former, is faster.", "latter"), "verb")
        # The fallback never fires on a "-ly" noun, adjective or name:
        # "family" / "daily" / "Kelly" is the follower, not an adverb,
        # so the pointer stays unread — the Run 42 counterexample and
        # its siblings, pinned.
        self.assertEqual(kind("The former family left the other house.", "former"), "")
        self.assertEqual(kind("The former family business is faster.", "former"), "")
        self.assertEqual(kind("The former daily routine is faster.", "former"), "")
        self.assertEqual(kind("The latter Kelly outshines the other.", "latter"), "")
        # A known "-ly" verb is never skipped: "rely" is in the verb
        # list, so the verb check still reads it.
        self.assertEqual(kind("The latter rely on caching.", "latter"), "verb")
        # Run 44: non-"-ly" adverbs the curated list did not know are
        # in it now — a known verb, a stem verb and an unknown verb via
        # the shape all fire through them, and they mix with curated
        # and "-ly"-fallback adverbs up to the cap of two.
        self.assertEqual(kind("The latter outright outshines the other.", "latter"), "verb")
        self.assertEqual(kind("The former downright dominates the other.", "former"), "verb")
        self.assertEqual(kind("The former already is faster.", "former"), "verb")
        self.assertEqual(kind("The latter maybe writes careful code.", "latter"), "verb")
        self.assertEqual(kind("The former rather is faster.", "former"), "verb")
        self.assertEqual(kind("The latter pretty outshines the other.", "latter"), "verb")
        self.assertEqual(kind("The second rather model is safer.", "second"), "noun")
        self.assertEqual(kind("The latter outright clearly outshines the other.", "latter"), "verb")
        self.assertEqual(kind("The former clearly outright is faster.", "former"), "verb")
        self.assertEqual(kind("The latter outright unambiguously outshines the other.", "latter"), "verb")
        self.assertEqual(kind("The latter outright very clearly outshines the other.", "latter"), "")
        # The skip works on both sides of a parenthetical contrast.
        self.assertEqual(kind("The latter, unlike the former, outright is faster.", "latter"), "verb")
        self.assertEqual(kind("The latter outright, unlike the former, is faster.", "latter"), "verb")
        # "rather than" / "instead of" are contrasts between the
        # pointer and its verb: the first pointer now reads through
        # them to its verb (the "than the latter" clause is skipped
        # like a parenthetical), and the second pointer is the OBJECT
        # of the contrast (Run 45 — the kind check looks backward
        # for a preceder before reading the verb, so "wins" is not
        # misread as the object's subject). "instead of" is checked
        # as a pair, not via bare "instead": sentence-initial
        # "Instead, the former wins." still reads the former as its
        # subject (pinned below).
        self.assertEqual(kind("The former rather than the latter wins.", "former"), "verb")
        self.assertEqual(kind("The former rather than the latter wins.", "latter"), "preceded")
        self.assertEqual(kind("The latter instead of the former wins.", "latter"), "verb")
        self.assertEqual(kind("The latter instead of the former wins.", "former"), "preceded")
        # The object half of a parenthetical contrast is "preceded"
        # too (Run 45 — before, it read the verb after the
        # parenthetical as its own subject); the subject half is
        # untouched.
        self.assertEqual(kind("The latter, unlike the former, is faster.", "former"), "preceded")
        self.assertEqual(kind("The former, compared with the latter, wins.", "latter"), "preceded")
        self.assertEqual(kind("The latter, rather than the former, is faster.", "former"), "preceded")
        self.assertEqual(kind("The latter, instead of the former, is faster.", "former"), "preceded")
        # A real subject after a fronted comparative phrase is NOT
        # preceded: the two-word lookback only fires on a preceder
        # right before the pointer.
        self.assertEqual(kind("More than the former, the latter wins.", "latter"), "verb")
        self.assertEqual(kind("More than the former, the latter wins.", "former"), "preceded")
        self.assertEqual(kind("Instead, the former wins.", "former"), "verb")
        # Run 46: "in place of" / "in lieu of" are three-word contrast
        # phrases — the kind check looks back three words for them,
        # and the first pointer reads through the phrase to its verb.
        self.assertEqual(kind("The former in place of the latter wins.", "former"), "verb")
        self.assertEqual(kind("The former in place of the latter wins.", "latter"), "preceded")
        self.assertEqual(kind("The latter in lieu of the former wins.", "latter"), "verb")
        self.assertEqual(kind("The latter in lieu of the former wins.", "former"), "preceded")
        self.assertEqual(kind("The former in lieu of the latter is faster.", "former"), "verb")
        self.assertEqual(kind("The former in lieu of the latter is faster.", "latter"), "preceded")
        # The object half of a parenthetical "in place of" is
        # "preceded" too; the subject half reads its verb through it.
        self.assertEqual(kind("The former, in place of the latter, wins.", "former"), "verb")
        self.assertEqual(kind("The former, in place of the latter, wins.", "latter"), "preceded")
        self.assertEqual(kind("The latter, in lieu of the former, is faster.", "latter"), "verb")
        self.assertEqual(kind("The latter, in lieu of the former, is faster.", "former"), "preceded")
        # Adverbs on either side of the phrase still read through.
        self.assertEqual(kind("The former clearly in place of the latter wins.", "former"), "verb")
        self.assertEqual(kind("The former in place of the latter clearly wins.", "former"), "verb")
        # A fronted "in place of" / "in lieu of" phrase does not steal
        # the subject: the latter reads its verb, and the fronted
        # pointer itself is the object of its own phrase.
        self.assertEqual(kind("In place of the former, the latter wins.", "latter"), "verb")
        self.assertEqual(kind("In place of the former, the latter wins.", "former"), "preceded")
        self.assertEqual(kind("In lieu of the former, the latter wins.", "latter"), "verb")
        # The phrase only skips when it points at the other side, and
        # a bare phrase with no verb after it fails closed.
        self.assertEqual(kind("The former in place of the download wins.", "former"), "")
        self.assertEqual(kind("The former in place of the latter.", "former"), "")
        self.assertEqual(kind("The former in place of the latter.", "latter"), "preceded")
        # Run 47: "in preference to" — same three-word shape, different
        # family (preference, not substitution). The probe measured
        # the bug before the change: the latter misread "wins" as its
        # own subject while the former read nothing.
        self.assertEqual(kind("The former in preference to the latter wins.", "former"), "verb")
        self.assertEqual(kind("The former in preference to the latter wins.", "latter"), "preceded")
        self.assertEqual(kind("The latter in preference to the former wins.", "latter"), "verb")
        self.assertEqual(kind("The latter in preference to the former wins.", "former"), "preceded")
        self.assertEqual(kind("The former in preference to the latter is faster.", "former"), "verb")
        self.assertEqual(kind("The former in preference to the latter is faster.", "latter"), "preceded")
        # The object half of a parenthetical "in preference to" is
        # "preceded" too; the subject half reads its verb through it.
        self.assertEqual(kind("The former, in preference to the latter, wins.", "former"), "verb")
        self.assertEqual(kind("The former, in preference to the latter, wins.", "latter"), "preceded")
        self.assertEqual(kind("The latter, in preference to the former, is faster.", "latter"), "verb")
        self.assertEqual(kind("The latter, in preference to the former, is faster.", "former"), "preceded")
        # Adverbs on either side of the phrase still read through.
        self.assertEqual(kind("The former clearly in preference to the latter wins.", "former"), "verb")
        self.assertEqual(kind("The former in preference to the latter clearly wins.", "former"), "verb")
        # A fronted "in preference to" phrase does not steal the
        # subject: the latter reads its verb, and the fronted pointer
        # itself is the object of its own phrase.
        self.assertEqual(kind("In preference to the former, the latter wins.", "latter"), "verb")
        self.assertEqual(kind("In preference to the former, the latter wins.", "former"), "preceded")
        # The phrase only skips when it points at the other side, and
        # a bare phrase with no verb after it fails closed.
        self.assertEqual(kind("The former in preference to the download wins.", "former"), "")
        self.assertEqual(kind("The former in preference to the latter.", "former"), "")
        self.assertEqual(kind("The former in preference to the latter.", "latter"), "preceded")
        # Run 48: "in favour of" / "in favor of" — same three-word
        # shape, preference family, British and American spellings
        # both. The probe measured the bug before the change: the
        # latter misread "wins" as its own subject while the former
        # read nothing.
        self.assertEqual(kind("The former in favour of the latter wins.", "former"), "verb")
        self.assertEqual(kind("The former in favour of the latter wins.", "latter"), "preceded")
        self.assertEqual(kind("The latter in favour of the former wins.", "latter"), "verb")
        self.assertEqual(kind("The latter in favour of the former wins.", "former"), "preceded")
        self.assertEqual(kind("The former in favor of the latter wins.", "former"), "verb")
        self.assertEqual(kind("The former in favor of the latter wins.", "latter"), "preceded")
        self.assertEqual(kind("The latter in favor of the former wins.", "latter"), "verb")
        self.assertEqual(kind("The latter in favor of the former wins.", "former"), "preceded")
        self.assertEqual(kind("The former in favour of the latter is faster.", "former"), "verb")
        self.assertEqual(kind("The former in favour of the latter is faster.", "latter"), "preceded")
        # The object half of a parenthetical "in favour of" is
        # "preceded" too; the subject half reads its verb through it.
        self.assertEqual(kind("The former, in favour of the latter, wins.", "former"), "verb")
        self.assertEqual(kind("The former, in favour of the latter, wins.", "latter"), "preceded")
        self.assertEqual(kind("The latter, in favor of the former, is faster.", "latter"), "verb")
        self.assertEqual(kind("The latter, in favor of the former, is faster.", "former"), "preceded")
        # Adverbs on either side of the phrase still read through.
        self.assertEqual(kind("The former clearly in favor of the latter wins.", "former"), "verb")
        self.assertEqual(kind("The former in favour of the latter clearly wins.", "former"), "verb")
        # A fronted "in favour of" phrase does not steal the
        # subject: the latter reads its verb, and the fronted pointer
        # itself is the object of its own phrase.
        self.assertEqual(kind("In favour of the former, the latter wins.", "latter"), "verb")
        self.assertEqual(kind("In favour of the former, the latter wins.", "former"), "preceded")
        self.assertEqual(kind("In favor of the former, the latter wins.", "latter"), "verb")
        # Run 49: "as opposed to" — same three-word shape. The probe
        # measured the bug before the change: the latter was already
        # "preceded" (via "opposed" in the preceders) while the former
        # read nothing, so the fact stayed shared.
        self.assertEqual(kind("The former as opposed to the latter wins.", "former"), "verb")
        self.assertEqual(kind("The former as opposed to the latter wins.", "latter"), "preceded")
        self.assertEqual(kind("The latter as opposed to the former wins.", "latter"), "verb")
        self.assertEqual(kind("The latter as opposed to the former wins.", "former"), "preceded")
        self.assertEqual(kind("The former as opposed to the latter is faster.", "former"), "verb")
        self.assertEqual(kind("The former as opposed to the latter is faster.", "latter"), "preceded")
        # The object half of a parenthetical "as opposed to" is
        # "preceded" too; the subject half reads its verb through it.
        self.assertEqual(kind("The former, as opposed to the latter, wins.", "former"), "verb")
        self.assertEqual(kind("The former, as opposed to the latter, wins.", "latter"), "preceded")
        self.assertEqual(kind("The latter, as opposed to the former, is faster.", "latter"), "verb")
        self.assertEqual(kind("The latter, as opposed to the former, is faster.", "former"), "preceded")
        # Adverbs on either side of the phrase still read through.
        self.assertEqual(kind("The former clearly as opposed to the latter wins.", "former"), "verb")
        self.assertEqual(kind("The former as opposed to the latter clearly wins.", "former"), "verb")
        # A fronted "as opposed to" phrase does not steal the
        # subject: the latter reads its verb, and the fronted pointer
        # itself is the object of its own phrase.
        self.assertEqual(kind("As opposed to the former, the latter wins.", "latter"), "verb")
        self.assertEqual(kind("As opposed to the former, the latter wins.", "former"), "preceded")
        self.assertEqual(kind("As opposed to the latter, the former wins.", "former"), "verb")
        # The phrase only skips when it points at the other side, and
        # a bare phrase with no verb after it fails closed. Run 64:
        # "the other" points at the other side too, so the former
        # reads "wins" through it (the "download" pin still fails
        # closed — it names no side at all).
        self.assertEqual(kind("The former as opposed to the download wins.", "former"), "")
        self.assertEqual(kind("The former as opposed to the other wins.", "former"), "verb")
        self.assertEqual(kind("The former as opposed to the latter.", "former"), "")
        self.assertEqual(kind("The former as opposed to the latter.", "latter"), "preceded")
        # "opposed" as a genuine verb is not stolen: the Run 41 shape
        # rule still reads it ("opposed" followed by "the latter").
        self.assertEqual(kind("The former opposed the latter.", "former"), "verb")
        # Run 50: "in contrast to" — same three-word shape. The probe
        # measured the bug before the change: the latter was already
        # "preceded" (via "contrast" in the preceders) while the former
        # read nothing, so the fact stayed shared.
        self.assertEqual(kind("The former in contrast to the latter wins.", "former"), "verb")
        self.assertEqual(kind("The former in contrast to the latter wins.", "latter"), "preceded")
        self.assertEqual(kind("The latter in contrast to the former wins.", "latter"), "verb")
        self.assertEqual(kind("The latter in contrast to the former wins.", "former"), "preceded")
        self.assertEqual(kind("The former in contrast to the latter is faster.", "former"), "verb")
        self.assertEqual(kind("The former in contrast to the latter is faster.", "latter"), "preceded")
        # The object half of a parenthetical "in contrast to" is
        # "preceded" too; the subject half reads its verb through it.
        self.assertEqual(kind("The former, in contrast to the latter, wins.", "former"), "verb")
        self.assertEqual(kind("The former, in contrast to the latter, wins.", "latter"), "preceded")
        self.assertEqual(kind("The latter, in contrast to the former, is faster.", "latter"), "verb")
        self.assertEqual(kind("The latter, in contrast to the former, is faster.", "former"), "preceded")
        # Adverbs on either side of the phrase still read through.
        self.assertEqual(kind("The former clearly in contrast to the latter wins.", "former"), "verb")
        self.assertEqual(kind("The former in contrast to the latter clearly wins.", "former"), "verb")
        # A fronted "in contrast to" phrase does not steal the
        # subject: the latter reads its verb, and the fronted pointer
        # itself is the object of its own phrase.
        self.assertEqual(kind("In contrast to the former, the latter wins.", "latter"), "verb")
        self.assertEqual(kind("In contrast to the former, the latter wins.", "former"), "preceded")
        self.assertEqual(kind("In contrast to the latter, the former wins.", "former"), "verb")
        # The phrase only skips when it points at the other side, and
        # a bare phrase with no verb after it fails closed. Run 64:
        # "the other" points at the other side too (see the
        # "as opposed to" pins above).
        self.assertEqual(kind("The former in contrast to the download wins.", "former"), "")
        self.assertEqual(kind("The former in contrast to the other wins.", "former"), "verb")
        self.assertEqual(kind("The former in contrast to the latter.", "former"), "")
        self.assertEqual(kind("The former in contrast to the latter.", "latter"), "preceded")
        # Run 51: "in comparison to" / "in comparison with" — same
        # three-word shape, but the worst version of the bug: the
        # probe measured the latter reading "wins" as its own verb
        # while the former read nothing, so the fact landed on the
        # wrong side. Both halves were missing — "comparison" is no
        # preceder — so the three-word lookback is load-bearing
        # here, not belt and braces.
        for phrase in ("in comparison to", "in comparison with"):
            self.assertEqual(kind(f"The former {phrase} the latter wins.", "former"), "verb")
            self.assertEqual(kind(f"The former {phrase} the latter wins.", "latter"), "preceded")
            self.assertEqual(kind(f"The latter {phrase} the former wins.", "latter"), "verb")
            self.assertEqual(kind(f"The latter {phrase} the former wins.", "former"), "preceded")
        self.assertEqual(kind("The former in comparison to the latter is faster.", "former"), "verb")
        self.assertEqual(kind("The former in comparison to the latter is faster.", "latter"), "preceded")
        # The object half of a parenthetical "in comparison to/with"
        # is "preceded" too; the subject half reads its verb through it.
        self.assertEqual(kind("The former, in comparison to the latter, wins.", "former"), "verb")
        self.assertEqual(kind("The former, in comparison to the latter, wins.", "latter"), "preceded")
        self.assertEqual(kind("The latter, in comparison with the former, is faster.", "latter"), "verb")
        self.assertEqual(kind("The latter, in comparison with the former, is faster.", "former"), "preceded")
        # Adverbs on either side of the phrase still read through.
        self.assertEqual(kind("The former clearly in comparison to the latter wins.", "former"), "verb")
        self.assertEqual(kind("The former in comparison with the latter clearly wins.", "former"), "verb")
        # A fronted "in comparison to/with" phrase does not steal
        # the subject: the latter reads its verb, and the fronted
        # pointer itself is the object of its own phrase.
        self.assertEqual(kind("In comparison to the former, the latter wins.", "latter"), "verb")
        self.assertEqual(kind("In comparison to the former, the latter wins.", "former"), "preceded")
        self.assertEqual(kind("In comparison with the latter, the former wins.", "former"), "verb")
        # The phrase only skips when it points at the other side, and
        # a bare phrase with no verb after it fails closed. Run 64:
        # "the other" points at the other side too (see the
        # "as opposed to" pins above).
        self.assertEqual(kind("The former in comparison to the download wins.", "former"), "")
        self.assertEqual(kind("The former in comparison with the other wins.", "former"), "verb")
        self.assertEqual(kind("The former in comparison to the latter.", "former"), "")
        self.assertEqual(kind("The former in comparison to the latter.", "latter"), "preceded")
        # "compared" as a genuine verb is not stolen: the Run 41 shape
        # rule still reads it ("compared" followed by "the latter").
        self.assertEqual(kind("The former compared the latter.", "former"), "verb")
        # Run 52: the prepositional object — the Run 41 shape rule
        # gains one preposition between verb and object, and a
        # pointer after [word, preposition] is the object. All four
        # prepositions, both directions, both halves of the kind:
        for verb, prep in (
            ("contrasts", "with"),
            ("differs", "from"),
            ("clashes", "with"),
            ("competes", "against"),
            ("contrasts", "to"),
            ("varies", "from"),
            ("deviates", "from"),
            ("diverges", "from"),
        ):
            self.assertEqual(kind(f"The former {verb} {prep} the latter.", "former"), "verb")
            self.assertEqual(kind(f"The former {verb} {prep} the latter.", "latter"), "preceded")
            self.assertEqual(kind(f"The latter {verb} {prep} the former.", "latter"), "verb")
            self.assertEqual(kind(f"The latter {verb} {prep} the former.", "former"), "preceded")
        # The trailing-verb variant needs the backward half too:
        # without it the latter reads "wins" as its own subject and
        # the fact goes shared-"both" instead of the true subject.
        self.assertEqual(kind("The former contrasts with the latter wins.", "former"), "verb")
        self.assertEqual(kind("The former contrasts with the latter wins.", "latter"), "preceded")
        self.assertEqual(kind("The latter differs from the former is faster.", "latter"), "verb")
        self.assertEqual(kind("The latter differs from the former is faster.", "former"), "preceded")
        # Adverbs between verb and preposition read through (up to
        # two), and so do adverbs before the verb.
        self.assertEqual(kind("The former contrasts clearly with the latter.", "former"), "verb")
        self.assertEqual(kind("The former differs greatly from the latter.", "former"), "verb")
        self.assertEqual(kind("The former clearly contrasts with the latter.", "former"), "verb")
        # "in contrast with" — the "with" sibling: lookback + skip.
        self.assertEqual(kind("The former in contrast with the latter wins.", "former"), "verb")
        self.assertEqual(kind("The former in contrast with the latter wins.", "latter"), "preceded")
        self.assertEqual(kind("In contrast with the former, the latter wins.", "latter"), "verb")
        self.assertEqual(kind("In contrast with the former, the latter wins.", "former"), "preceded")
        # A fronted dative still reads its verb — the backward rule
        # needs two words before the pointer.
        self.assertEqual(kind("To the latter belongs the prize.", "latter"), "verb")
        # Run 53: a fronted dative with a leading word — the word
        # before "to" is a conjunction / discourse adverb, so the
        # "to" heads a new clause and the pointer reads its verb.
        # (Several leaders are in _POINTER_ADVERBS too — "also",
        # "even", "however", "just", "still", "yet" — which is
        # expected: they ARE adverbs. The leader check reads the
        # slot before "to", never the follower slot, so the adverb
        # skip can never interfere with it.)
        for leader in (
            "And",
            "But",
            "So",
            "Then",
            "Also",
            "Yet",
            "However,",
            "Still,",
            "Now",
            "Well,",
            "Even",
            "Just",
            "Only",
        ):
            self.assertEqual(kind(f"{leader} to the latter belongs the prize.", "latter"), "verb")
            self.assertEqual(kind(f"{leader} to the former belongs the prize.", "former"), "verb")
        self.assertEqual(kind("And so to the latter belongs the prize.", "latter"), "verb")
        self.assertEqual(kind("And to the second belongs the prize.", "second"), "verb")
        self.assertEqual(kind("To the second belongs the prize.", "second"), "verb")
        # The guard never fires on a genuine object: the word
        # before "to" is a verb or a noun, no leader.
        self.assertEqual(kind("The former gives the prize to the latter.", "latter"), "preceded")
        self.assertEqual(kind("The latter belongs to the former.", "former"), "preceded")
        # Scoped to "to": a parenthetical "with" phrase still reads
        # as the object. Run 54: a fronted "with" phrase with a
        # leading word, and a prepositional lead-in before a dative,
        # now read their verb instead (deliberate semantic change —
        # see the Run 54 kind pins below).
        self.assertEqual(kind("It is cheap, with the latter close behind.", "latter"), "preceded")
        self.assertEqual(kind("And with the latter comes the prize.", "latter"), "verb")
        self.assertEqual(kind("In the end, to the latter belongs the prize.", "latter"), "verb")
        # Run 54: a fronted "with" phrase — the leader before
        # "with" plus a verb + article object after the pointer.
        # All thirteen leaders, both directions; the parenthetical
        # and adverb variants read through the skips.
        for leader in (
            "And",
            "But",
            "So",
            "Then",
            "Also",
            "Yet",
            "However,",
            "Still,",
            "Now",
            "Well,",
            "Even",
            "Just",
            "Only",
        ):
            self.assertEqual(kind(f"{leader} with the latter comes the prize.", "latter"), "verb")
            self.assertEqual(kind(f"{leader} with the former comes the prize.", "former"), "verb")
        self.assertEqual(kind("And so with the latter comes the prize.", "latter"), "verb")
        self.assertEqual(kind("And with the second comes the prize.", "second"), "verb")
        self.assertEqual(kind("And with the latter arrives the package.", "latter"), "verb")
        self.assertEqual(kind("And with the latter came the prize.", "latter"), "verb")
        self.assertEqual(kind("And with the latter clearly comes the prize.", "latter"), "verb")
        self.assertEqual(
            kind("And with the latter, unlike the former, comes the prize.", "latter"), "verb"
        )
        # Both halves are needed: no leader, no rescue — a genuine
        # object ("contrasts with") and a parenthetical ("close
        # behind") still read as the object even when the follower
        # is a verb with an article object after it.
        self.assertEqual(
            kind("The former contrasts with the latter wins the prize.", "latter"), "preceded"
        )
        self.assertEqual(
            kind("It is cheap, and with the latter close behind.", "latter"), "preceded"
        )
        self.assertEqual(kind("The former, with the latter, wins.", "latter"), "preceded")
        # No article after the verb, no rescue — but a bare noun
        # object and an unknown verb both rescue now (Run 55 —
        # deliberate semantic change, see the Run 55 kind pins
        # below).
        self.assertEqual(kind("And with the latter comes victory.", "latter"), "verb")
        self.assertEqual(kind("And with the latter comes.", "latter"), "preceded")
        self.assertEqual(kind("And with the latter outshines the prize.", "latter"), "verb")
        # Run 54: a fronted dative behind a prepositional lead-in —
        # a comma or semicolon right before "to" ends the previous
        # clause, so the pointer reads its verb.
        self.assertEqual(kind("In the end, to the former belongs the prize.", "former"), "verb")
        self.assertEqual(kind("In the end; to the latter belongs the prize.", "latter"), "verb")
        self.assertEqual(
            kind("At the end of the day, to the latter belongs the prize.", "latter"), "verb"
        )
        self.assertEqual(kind("In the end, to the second belongs the prize.", "second"), "verb")
        # Run 55: a colon joins the comma/semicolon as a clause
        # boundary before "to" — and the same punctuation rescues
        # a fronted "with" phrase, as long as the pointer is
        # followed by its verb and not by a closing comma.
        self.assertEqual(kind("Note: to the latter belongs the prize.", "latter"), "verb")
        self.assertEqual(kind("Note: to the second belongs the prize.", "second"), "verb")
        self.assertEqual(kind("At 10:30 to the latter belongs the prize.", "latter"), "preceded")
        self.assertEqual(kind("In the end, with the latter comes the prize.", "latter"), "verb")
        self.assertEqual(kind("Note: with the latter comes the prize.", "latter"), "verb")
        self.assertEqual(kind("Note: with the second comes the prize.", "second"), "verb")
        # A closing comma after the pointer means the phrase was
        # parenthetical — the verb belongs to the earlier subject:
        self.assertEqual(kind("The former, with the latter, wins the prize.", "latter"), "preceded")
        # Run 56: the close guard reads the clause, not just the
        # comma — a comma after the pointer closes the phrase only
        # when the clause before it already has a pointer subject
        # still waiting for its verb. A lead-in with no such
        # subject is only a pause or a parenthetical contrast, so
        # the pointer reads its verb now (Run 55 pins flipped —
        # deliberate change, probe-measured).
        self.assertEqual(kind("In the end, with the latter, comes the prize.", "latter"), "verb")
        self.assertEqual(
            kind("Note: with the latter, unlike the former, comes the prize.", "latter"),
            "verb",
        )
        self.assertEqual(
            kind("In the end, with the latter, unlike the former, comes the prize.", "latter"),
            "verb",
        )
        self.assertEqual(kind("In the end, with the second, comes the prize.", "second"), "verb")
        self.assertEqual(
            kind("Note: with the second, unlike the first, comes the prize.", "second"), "verb"
        )
        # The leader half gets the same guard: a verb-less subject
        # before "with" owns the verb after the comma, even behind
        # a leader — and even when a parenthetical contrast sits
        # between the pointer and the verb.
        self.assertEqual(
            kind("The former, and with the latter, wins the prize.", "latter"), "preceded"
        )
        self.assertEqual(
            kind("The latter, and with the former, wins the prize.", "former"), "preceded"
        )
        self.assertEqual(
            kind("The former, and with the latter, unlike the former, wins the prize.", "latter"),
            "preceded",
        )
        # A subject that already has its verb is a finished clause,
        # so the verb after the comma belongs to the pointer:
        self.assertEqual(
            kind("The former wins, and with the latter, comes the prize.", "latter"), "verb"
        )
        self.assertEqual(
            kind("The former wins, with the latter, comes the prize.", "latter"), "verb"
        )
        # A pointer in an earlier sentence never blocks a later
        # fronted phrase — the guard reads only the current clause:
        self.assertEqual(
            kind("The former, slow and steady. In the end, with the latter, comes the prize.", "latter"),
            "verb",
        )
        # Run 55: a bare-noun object and an unknown verb in a
        # fronted "with" phrase — all thirteen leaders, both
        # directions, plus the ordinal follow/appear cases.
        for leader in (
            "And",
            "But",
            "So",
            "Then",
            "Also",
            "Yet",
            "However,",
            "Still,",
            "Now",
            "Well,",
            "Even",
            "Just",
            "Only",
        ):
            self.assertEqual(kind(f"{leader} with the latter comes victory.", "latter"), "verb")
            self.assertEqual(kind(f"{leader} with the former comes victory.", "former"), "verb")
            self.assertEqual(kind(f"{leader} with the latter outshines the prize.", "latter"), "verb")
            self.assertEqual(kind(f"{leader} with the former outshines the prize.", "former"), "verb")
        self.assertEqual(kind("And with the second follows the prize.", "second"), "verb")
        self.assertEqual(kind("And with the second appears the prize.", "second"), "verb")
        self.assertEqual(kind("And with the second clearly comes the prize.", "second"), "verb")
        # The bare noun is a real noun: denylist words and
        # verb/noun homographs still fail closed.
        self.assertEqual(kind("And with the latter comes home.", "latter"), "preceded")
        self.assertEqual(kind("And with the latter comes today.", "latter"), "preceded")
        self.assertEqual(kind("And with the latter comes change.", "latter"), "preceded")
        self.assertEqual(kind("And with the latter comes the change.", "latter"), "verb")
        # A noun in the unknown-verb slot with no article after it
        # still fails closed — the article check is the guard.
        self.assertEqual(kind("And with the latter CEO wins the prize.", "latter"), "preceded")
        self.assertEqual(kind("And with the latter step wins the prize.", "latter"), "preceded")
        # The punctuation must sit immediately before "to": a comma
        # elsewhere never rescues a genuine object.
        self.assertEqual(
            kind("The former, in the end, gave the prize to the latter.", "latter"), "preceded"
        )
        # A dislocated object with a comma before "to" is rescued
        # from "preceded" but finds no verb after the pointer, so
        # it reads as no pointer at all — the fact still attributes
        # on the former alone (pinned at fact level).
        self.assertEqual(kind("The former gave the prize, to the latter.", "latter"), "")
        # The noun use of "contrast" never reads as a verb.
        self.assertEqual(kind("The former contrast between the two is stark.", "former"), "")
        self.assertEqual(kind("The former contrast was stark.", "former"), "")
        # The preposition only skips to a pointer or "the other".
        self.assertEqual(kind("The former contrasts with the download wins.", "former"), "")
        # The trade-off, pinned: any unknown verb in the shape
        # counts, so "lives with" reads like "hugs" already did.
        self.assertEqual(kind("The former lives with the latter.", "former"), "verb")
        self.assertEqual(kind("The former eats with the latter.", "former"), "verb")
        # The phrase only skips when it points at the other side, and
        # a bare phrase with no verb after it fails closed.
        self.assertEqual(kind("The former in favour of the download wins.", "former"), "")
        self.assertEqual(kind("The former in favour of the latter.", "former"), "")
        self.assertEqual(kind("The former in favour of the latter.", "latter"), "preceded")
        self.assertEqual(kind("The former in favor of the download wins.", "former"), "")
        self.assertEqual(kind("The former in favor of the latter.", "former"), "")
        self.assertEqual(kind("The former in favor of the latter.", "latter"), "preceded")
        # The leak controls still hold with a new adverb in the
        # sentence: the role noun / step is the first word after the
        # pointer, so the skip never gets a chance to look past it.
        self.assertEqual(kind("The former employee outright left the other office.", "former"), "")
        self.assertEqual(kind("The first step outright needs more time.", "first"), "")
        # Words deliberately left out of the list are never skipped:
        # "well" is a noun, "so" heads "so-called", "fast" is an
        # adjective before a listed noun, "back" heads "back end".
        self.assertEqual(kind("The latter well runs dry.", "latter"), "")
        self.assertEqual(kind("The former so-called CEO praised the tool.", "former"), "")
        self.assertEqual(kind("The former fast service wins.", "former"), "")
        self.assertEqual(kind("The former back end runs faster.", "former"), "")
        # A non-"-ly" unknown word still fails closed.
        self.assertEqual(kind("The latter banana outshines the other.", "latter"), "")
        # A third adverb fails closed — the skip stops at two, and
        # "clearly" is not a verb, a noun, or followed by "the other".
        self.assertEqual(kind("The latter really very clearly outshines the other.", "latter"), "")
        # A word that is not an adverb in the slot fails closed too.
        self.assertEqual(kind("The latter banana outshines the other.", "latter"), "")
        # A role noun still blocks the skip even with an adverb later
        # in the sentence ("employee" is the follower, not the verb).
        self.assertEqual(kind("The former employee clearly left the other office.", "former"), "")
        self.assertEqual(kind("The second model is safer.", "second"), "noun")
        self.assertEqual(kind("The latter models are faster.", "latter"), "noun")
        self.assertEqual(kind("The first one wins on speed.", "first"), "noun")
        self.assertEqual(kind("The first is faster than the second.", "second"), "preceded")
        self.assertEqual(kind("The former is faster than the latter.", "latter"), "preceded")
        self.assertEqual(kind("It is cheap, unlike the latter.", "latter"), "preceded")
        self.assertEqual(kind("It is faster compared with the latter.", "latter"), "preceded")
        self.assertEqual(kind("The first step is to install it.", "first"), "")
        self.assertEqual(kind("The first step needs more time.", "first"), "")
        self.assertEqual(kind("The former CEO praised the tool.", "former"), "")
        self.assertEqual(kind("The former founder built the tool.", "former"), "")
        self.assertEqual(kind("The first time I tried it.", "first"), "")
        # Parenthetical contrast: the real follower is the verb after it.
        self.assertEqual(kind("The latter, unlike the former, is faster.", "latter"), "verb")
        self.assertEqual(kind("The former, unlike the latter, is faster.", "former"), "verb")
        # No follower at all (pointer ends the fact) is not a pointer.
        # Run 58: except when it is already the direct object — the
        # backward rule fires before any follower is read, so
        # "Compare the former." reads "preceded" now (the former IS
        # the object of "compare"). The fact still lands shared either
        # way (no subject pointer), and the semantic pass may now use
        # the object side as an exclusion, the Run 40 design.
        self.assertEqual(kind("Compare the former.", "former"), "preceded")
        # Run 57: the shape rules' verb slot is validated. A pointer
        # that is already the direct object of the clause before it
        # is not resurrected as a subject by a following shape — the
        # word before "the <pointer>" is a verb, listed ("beats")
        # or unknown ("trounces"), and a conjunction in the verb
        # slot ("and with the former") is a new clause, not a verb
        # phrase. The adverb leaders reach the direct-object rule
        # instead (they are skipped first), and the same guard
        # catches them there.
        # Run 58: the kind pins above now read "preceded", not "" —
        # the latter IS the direct object of "beats"/"trounces"
        # there, so the direct-object backward rule fires before any
        # follower is read. The facts still land on A (the former
        # reads its verb), only the kind is now honest.
        self.assertEqual(
            kind("The former beats the latter, and with the former comes the prize.", "latter"),
            "preceded",
        )
        self.assertEqual(
            kind("The former beats the latter, and with the former comes the prize.", "former"),
            "verb",
        )
        self.assertEqual(
            kind("The former beats the latter, still with the former comes the prize.", "latter"),
            "preceded",
        )
        self.assertEqual(
            kind("The former trounces the latter, and with the former comes the prize.", "latter"),
            "preceded",
        )
        self.assertEqual(
            kind("The former beats the latter and the former wins.", "latter"), "preceded"
        )
        self.assertEqual(
            kind("The former beats the latter, and with the other comes the prize.", "latter"),
            "preceded",
        )
        # Run 58: the direct-object backward rule at kind level. A
        # listed verb ("beats") and an unknown one ("trounces")
        # before "the <pointer>" both make it the object, so the
        # dangling verb after it is never read as its own subject —
        # and a noun follower reads as the object too.
        self.assertEqual(
            kind("The former beats the latter wins the prize.", "latter"), "preceded"
        )
        self.assertEqual(
            kind("The former beats the latter wins the prize.", "former"), "verb"
        )
        self.assertEqual(
            kind("The latter trounces the former wins the prize.", "former"), "preceded"
        )
        self.assertEqual(
            kind("The former beats the latter clearly wins the prize.", "latter"), "preceded"
        )
        self.assertEqual(
            kind("The former beats the latter, wins the prize.", "latter"), "preceded"
        )
        self.assertEqual(kind("The former beats the latter model.", "latter"), "preceded")
        self.assertEqual(kind("The former beats the latter model wins.", "latter"), "preceded")
        self.assertEqual(kind("The guide beats the latter wins the award.", "latter"), "preceded")
        # A subordinator before the pointer heads a new clause — the
        # pointer is that clause's subject and reads its verb.
        self.assertEqual(kind("The former said that the latter wins.", "latter"), "verb")
        self.assertEqual(kind("The former wins before the latter starts.", "latter"), "verb")
        self.assertEqual(kind("The former wins because the latter fails.", "latter"), "verb")
        self.assertEqual(kind("I doubt whether the latter wins.", "latter"), "verb")
        # A complement-taking verb takes a clause, not a direct
        # object — the pointer after one reads its verb too.
        self.assertEqual(kind("Everyone knows the latter wins.", "latter"), "verb")
        self.assertEqual(kind("The guide said the latter wins the award.", "latter"), "verb")
        self.assertEqual(kind("The former said the latter wins.", "latter"), "verb")
        self.assertEqual(kind("The former claims the latter is faster.", "latter"), "verb")
        # Run 59: a discourse adverbial before the pointer heads a
        # new clause — the pointer is that clause's subject and reads
        # its verb, with or without a comma. The Run 58 residual
        # ("Instead the former wins." was "preceded") flips to "verb".
        for lead_in in (
            "Instead", "Meanwhile", "However", "Thus", "Hence",
            "Perhaps", "Maybe", "Surely", "Certainly", "Indeed",
            "Anyway", "Finally", "Clearly", "Obviously", "Frankly",
            "Actually", "Unfortunately", "Therefore", "Moreover",
            "Furthermore", "Nevertheless", "Nonetheless",
            "Consequently", "Accordingly", "Overall", "Ultimately",
            "Initially", "Eventually", "Similarly", "Likewise",
            "Conversely", "Notably", "Importantly", "Interestingly",
            "Surprisingly", "Fortunately", "Sadly", "Basically",
            "Essentially", "Generally", "Typically",
        ):
            self.assertEqual(
                kind(f"{lead_in} the former wins.", "former"), "verb", lead_in
            )
            self.assertEqual(
                kind(f"{lead_in} the latter wins.", "latter"), "verb", lead_in
            )
        self.assertEqual(kind("Clearly the first wins.", "first"), "verb")
        # Run 60: a multi-word discourse marker before the pointer
        # heads a new clause — the pointer is that clause's subject
        # and reads its verb, the way the single words do above.
        # "in contrast" / "by contrast" read "verb" through the
        # lookback exclusion, not the phrase set (their last word
        # is already a preceder); "at first" through the pointer
        # words. The Run 59 residual ("In fact the former wins."
        # was "preceded") flips to "verb".
        for lead_in in (
            "In fact", "In other words", "In addition", "In conclusion",
            "In summary", "In short", "In brief", "In essence",
            "In practice", "In theory", "In reality", "In truth",
            "In effect", "In turn", "In comparison", "By comparison",
            "In response", "In return", "In exchange", "In the end",
            "In the long run", "In the short term", "In the long term",
            "In general", "In particular", "In any case", "In any event",
            "In the meantime", "In the first place", "In the second place",
            "In the main", "In the final analysis", "In the first instance",
            "On the other hand", "On the contrary", "On balance",
            "On average", "On the whole", "On reflection",
            "At the same time", "At last", "At least", "At most",
            "At best", "At worst", "By the way", "By the same token",
            "For example", "For instance", "For starters", "For one thing",
            "As a result", "As a matter of fact", "As it happens",
            "As it turns out", "As a rule", "To be fair", "To be honest",
            "To be sure", "To be frank", "All in all", "After all",
            "Above all", "In contrast", "By contrast", "At first",
        ):
            self.assertEqual(
                kind(f"{lead_in} the former wins.", "former"), "verb", lead_in
            )
            self.assertEqual(
                kind(f"{lead_in} the latter wins.", "latter"), "verb", lead_in
            )
        # The garbled two-claim form reads its second subject now —
        # a deliberate change from "preceded" (probe-measured).
        self.assertEqual(
            kind("The former beats in fact the latter wins the prize.", "latter"),
            "verb",
        )
        self.assertEqual(
            kind("The former beats in fact the latter wins the prize.", "former"),
            "verb",
        )
        # The garbled two-claim form reads its second subject now —
        # a deliberate change from "preceded" (probe-measured).
        self.assertEqual(
            kind("The former beats instead the latter wins the prize.", "latter"),
            "verb",
        )
        self.assertEqual(
            kind("The former beats instead the latter wins the prize.", "former"),
            "verb",
        )
        # The parenthetical skip: a subject-waiting pointer reads
        # the verb after "[leader] with the <pointer>" closes.
        self.assertEqual(
            kind("The former, and with the latter, wins the prize.", "former"), "verb"
        )
        self.assertEqual(
            kind("The former, and clearly with the latter, wins the prize.", "former"), "verb"
        )
        self.assertEqual(kind("The former with the latter wins.", "former"), "verb")
        self.assertEqual(kind("The latter with the former wins.", "latter"), "verb")
        # The clause-boundary cut: a word in an earlier sentence,
        # or a label before a colon, never counts as the verb
        # before this pointer.
        self.assertEqual(kind("X beats Y. The latter outshines the other.", "latter"), "verb")
        self.assertEqual(kind("Note: the latter contrasts with the former.", "latter"), "verb")
        # A leader before the pointer joins, it does not make it
        # an object — the subject after "and" still reads its verb.
        self.assertEqual(
            kind("It is cheap, and the latter contrasts with the former.", "latter"), "verb"
        )
        # The genuine shape rules are untouched: a listed verb, an
        # unknown verb and a prepositional object still prove the
        # pointer is the subject when it is not already an object.
        self.assertEqual(kind("The former contrasts with the latter.", "former"), "verb")
        self.assertEqual(kind("The latter outshines the other.", "latter"), "verb")
        self.assertEqual(kind("The former hugs the latter.", "former"), "verb")
        # Run 63: a parenthetical contrast between the verb and its
        # object is skipped the way the pre-verb one is — the
        # pointer still reads its verb. Every preceder in the live
        # set heads the skip (the same set the pre-verb skip uses),
        # pronouns and ordinals alike; a bare fragment after the
        # parenthetical still fails closed, and so does a
        # parenthetical with no pointer inside it.
        for preceder in sorted(_POINTER_PRECEDERS):
            self.assertEqual(
                kind(
                    f"And with the second outshines, {preceder} the former, the prize.",
                    "second",
                ),
                "verb",
                preceder,
            )
            self.assertEqual(
                kind(
                    f"And with the latter outshines, {preceder} the former, the prize.",
                    "latter",
                ),
                "verb",
                preceder,
            )
        self.assertEqual(
            kind("And with the second outshines, unlike the former, victory.", "second"),
            "verb",
        )
        self.assertEqual(
            kind("And with the second comes, unlike the former, the prize.", "second"),
            "verb",
        )
        self.assertEqual(
            kind("And with the second outshines, unlike the former.", "second"),
            "preceded",
        )
        self.assertEqual(
            kind("And with the second outshines, unlike the prize.", "second"),
            "preceded",
        )
        self.assertEqual(
            kind("And with the second CEO, unlike the former, the prize.", "second"),
            "verb",
        )
        self.assertEqual(
            kind("And with the second CEO, unlike the former, wins the prize.", "second"),
            "preceded",
        )
        # Run 64: a multi-word parenthetical contrast is skipped in
        # both positions, the way the single-word one is — every
        # phrase in the live set, pronouns and ordinals alike, and
        # "the other" counts as the pointer there too. The phrase
        # sets themselves are pinned by exact equality, so a phrase
        # added to the gate and not the skip (or the reverse) fails
        # here, not silently in a fact.
        self.assertEqual(
            _POINTER_CONTRAST_PHRASES_3,
            (
                ["in", "place", "of"],
                ["in", "lieu", "of"],
                ["in", "preference", "to"],
                ["in", "favour", "of"],
                ["in", "favor", "of"],
                ["as", "opposed", "to"],
                ["in", "contrast", "to"],
                ["in", "contrast", "with"],
                ["in", "comparison", "to"],
                ["in", "comparison", "with"],
            ),
        )
        self.assertEqual(
            _POINTER_CONTRAST_PHRASES_2,
            (
                ["compared", "with"],
                ["compared", "to"],
                ["instead", "of"],
            ),
        )
        _phrases_64 = tuple(
            " ".join(phrase)
            for phrase in _POINTER_CONTRAST_PHRASES_3 + _POINTER_CONTRAST_PHRASES_2
        )
        for phrase in _phrases_64:
            for pointer, word in (("latter", "former"), ("second", "first")):
                self.assertEqual(
                    kind(
                        f"And with the {pointer} outshines, {phrase} the {word}, the prize.",
                        pointer,
                    ),
                    "verb",
                    phrase,
                )
                self.assertEqual(
                    kind(
                        f"And with the {pointer}, {phrase} the {word}, comes the prize.",
                        pointer,
                    ),
                    "verb",
                    phrase,
                )
        # "the other" in the parenthetical, both positions, both
        # pointer kinds, and the multi-word phrase naming it.
        for pointer, word in (("latter", "former"), ("second", "first")):
            self.assertEqual(
                kind(
                    f"And with the {pointer} outshines, unlike the other, the prize.",
                    pointer,
                ),
                "verb",
            )
            self.assertEqual(
                kind(
                    f"And with the {pointer}, unlike the other, comes the prize.",
                    pointer,
                ),
                "verb",
            )
            self.assertEqual(
                kind(
                    f"And with the {pointer} outshines, in contrast to the other, the prize.",
                    pointer,
                ),
                "verb",
            )
        # The helper itself: one phrase skipped, adverbs re-skipped
        # after it, a doubled parenthetical left alone (only the
        # first phrase is ever skipped), a bare phrase with nothing
        # after it left alone (the Run 41 shape rule still needs
        # those words — "The former compared the latter." reads
        # "verb" on them), and no phrase left alone. The helper
        # returns the input list itself when nothing matches.
        _words_64 = ["in", "contrast", "to", "the", "former", "comes"]
        self.assertEqual(_skip_parenthetical_contrast(_words_64), ["comes"])
        self.assertEqual(
            _skip_parenthetical_contrast(["instead", "of", "the", "first", "clearly", "comes"]),
            ["comes"],
        )
        self.assertEqual(
            _skip_parenthetical_contrast(
                ["unlike", "the", "former", "unlike", "the", "latter", "comes"]
            ),
            ["unlike", "the", "latter", "comes"],
        )
        self.assertEqual(_skip_parenthetical_contrast(["compared", "the", "latter"]), ["compared", "the", "latter"])
        # No phrase at the head returns the input list itself.
        _no_phrase_64 = ["comes", "the", "prize"]
        self.assertIs(_skip_parenthetical_contrast(_no_phrase_64), _no_phrase_64)
        # "instead" is an adverb too, so the phrase is tried before
        # the adverbs are skipped — the kind still reads "verb"
        # through it, and a bare "instead of" fragment still fails
        # closed instead of misreading "of" as the verb.
        self.assertEqual(
            kind("And with the second outshines, instead of the former, the prize.", "second"),
            "verb",
        )
        self.assertEqual(
            kind("And with the latter, instead of the former.", "latter"),
            "preceded",
        )
        self.assertEqual(
            kind("And with the latter, instead of the former, close behind.", "latter"),
            "preceded",
        )
        self.assertEqual(
            kind("And with the second outshines, instead of the former.", "second"),
            "preceded",
        )
        # The close guard reads through the double parenthetical:
        # the former's verb is the one after the contrast phrase.
        self.assertEqual(
            kind("The former, and with the latter, in contrast to the former, wins the prize.", "former"),
            "verb",
        )
        self.assertEqual(
            kind("The former, and with the latter, in contrast to the former, wins the prize.", "latter"),
            "preceded",
        )
        # Run 65: a denylist word can never sit in the verb slot —
        # the whole live set fails closed to "preceded", "last"
        # included now — the denylist is checked before the verb
        # list, and "last" was its only word the verb list also
        # names ("lasts longer").
        for word in sorted(_FRONTED_ACCOMPANIMENT_NON_NOUNS):
            self.assertEqual(
                kind(f"And with the latter {word} the prize.", "latter"),
                "preceded",
                word,
            )
        # Run 66: a time adverbial between the pointer and its verb
        # is skipped — the sets are pinned exactly, the helper is
        # pinned by identity and by shape, and the kind reads the
        # verb after the phrase, fronted and plain alike.
        self.assertEqual(_FRONTED_TIME_HEADS, {"last", "next", "this"})
        self.assertEqual(
            _FRONTED_TIME_ADVERBIALS,
            {
                "yesterday", "today", "tomorrow", "tonight", "soon",
                "late", "now", "then",
            },
        )
        self.assertEqual(
            _FRONTED_TIME_NOUNS,
            {
                "week", "month", "year", "morning", "evening",
                "afternoon", "night", "weekend", "time", "day",
                "monday", "tuesday", "wednesday", "thursday",
                "friday", "saturday", "sunday",
                "spring", "summer", "autumn", "fall", "winter",
            },
        )
        # The helper itself: identity when nothing matches, one
        # phrase when it does, and a bare phrase never skipped.
        _no_time = ["wins", "the", "prize"]
        self.assertIs(_skip_time_adverbial(_no_time), _no_time)
        self.assertEqual(
            _skip_time_adverbial(["last", "week", "wins", "the", "prize"]),
            ["wins", "the", "prize"],
        )
        self.assertEqual(
            _skip_time_adverbial(["yesterday", "wins", "the", "prize"]),
            ["wins", "the", "prize"],
        )
        self.assertEqual(
            _skip_time_adverbial(
                ["last", "monday", "morning", "wins", "the", "prize"]
            ),
            ["wins", "the", "prize"],
        )
        self.assertEqual(
            _skip_time_adverbial(["last", "chance", "wins", "the", "prize"]),
            ["last", "chance", "wins", "the", "prize"],
        )
        self.assertEqual(_skip_time_adverbial(["yesterday"]), ["yesterday"])
        self.assertEqual(_skip_time_adverbial(["last", "week"]), ["last", "week"])
        # A stacked phrase with only the second time noun after it
        # still skips the first phrase — "morning" is the word after
        # it, and the verb check fails on it, so the bare form stays
        # shared all the same.
        self.assertEqual(
            _skip_time_adverbial(["last", "monday", "morning"]),
            ["morning"],
        )
        self.assertEqual(_skip_time_adverbial([]), [])
        # Fronted kind, both directions, two-word and single-word.
        for phrase in ("last week", "next month", "this morning", "last Monday"):
            self.assertEqual(
                kind(f"And with the latter {phrase} wins the prize.", "latter"),
                "verb",
                phrase,
            )
            self.assertEqual(
                kind(f"And with the former {phrase} wins the prize.", "former"),
                "verb",
                phrase,
            )
        for word in ("yesterday", "today", "now", "then"):
            self.assertEqual(
                kind(f"And with the latter {word} wins the prize.", "latter"),
                "verb",
                word,
            )
            self.assertEqual(
                kind(f"And with the former {word} wins the prize.", "former"),
                "verb",
                word,
            )
        # Plain kind, both directions — only "last week" ever read
        # before, and only by accident.
        for phrase in ("next week", "this morning", "yesterday", "now"):
            self.assertEqual(
                kind(f"The latter {phrase} wins the prize.", "latter"),
                "verb",
                phrase,
            )
            self.assertEqual(
                kind(f"The former {phrase} wins the prize.", "former"),
                "verb",
                phrase,
            )
        # A noun after the phrase reads the way its no-time twin
        # does ("model" is a listed noun, "step" is none of the
        # things the gate knows); a listed verb after it reads too.
        self.assertEqual(kind("The former yesterday model wins.", "former"), "noun")
        self.assertEqual(kind("The former yesterday step wins.", "former"), "")
        self.assertEqual(kind("The former next week report was wrong.", "former"), "verb")
        self.assertEqual(kind("The latter this morning meeting was cancelled.", "latter"), "")
        # A time phrase before a contrast phrase reads through the
        # parenthetical re-try, the no-time twin's reading.
        self.assertEqual(
            kind("The former yesterday in contrast to the latter wins.", "former"),
            "verb",
        )
        self.assertEqual(
            kind("The former yesterday compared with the latter wins.", "former"),
            "verb",
        )
        # The direct object is never resurrected by the skip.
        self.assertEqual(
            kind("The former beats the latter last week wins the prize.", "latter"),
            "preceded",
        )
        # The Run 55 trade-off, one clause further out: a noun in
        # the verb slot followed by an article object reads as a
        # verb ("CEO", "step"), while a "-ly" noun ("family") still
        # fails closed.
        self.assertEqual(
            kind("And with the latter yesterday CEO the prize.", "latter"), "verb"
        )
        self.assertEqual(
            kind("And with the latter yesterday step the prize.", "latter"), "verb"
        )
        self.assertEqual(
            kind("And with the latter yesterday family the prize.", "latter"),
            "preceded",
        )
        # Run 67: a second inverted clause after the first verb —
        # the second verb + its object is a second clause about the
        # same pointer, so the kind is "verb" again, both directions,
        # pronouns and ordinals.
        for verb2 in ("comes", "wins", "runs", "arrives"):
            self.assertEqual(
                kind(
                    f"And with the latter outshines, in contrast to the former, {verb2} the prize.",
                    "latter",
                ),
                "verb",
                verb2,
            )
            self.assertEqual(
                kind(
                    f"And with the second outshines, in contrast to the first, {verb2} the prize.",
                    "second",
                ),
                "verb",
                verb2,
            )
        self.assertEqual(
            kind("And with the latter wins, in contrast to the former, comes the prize.", "latter"),
            "verb",
        )
        self.assertEqual(
            kind("And with the second outshines, comes victory.", "second"),
            "verb",
        )
        # A bare second verb, a denylist word in the second slot, a
        # noun there, and a denylist object after it all fail closed.
        self.assertEqual(
            kind("And with the latter outshines, in contrast to the former, comes.", "latter"),
            "preceded",
        )
        self.assertEqual(
            kind("And with the latter outshines, in contrast to the former, last the prize.", "latter"),
            "preceded",
        )
        self.assertEqual(
            kind("And with the latter outshines, in contrast to the former, model wins the prize.", "latter"),
            "preceded",
        )
        self.assertEqual(
            kind("And with the latter outshines, in contrast to the former, comes home.", "latter"),
            "preceded",
        )
        # A time adverbial before the second verb and a parenthetical
        # after it are further positions — still "preceded", pinned.
        self.assertEqual(
            kind("And with the latter outshines, yesterday comes the prize.", "latter"),
            "preceded",
        )
        self.assertEqual(
            kind("And with the latter outshines, in contrast to the former, comes, unlike the former, the prize.", "latter"),
            "preceded",
        )

    def test_word_stems_units(self):
        self.assertIn("write", _word_stems("writes"))
        self.assertIn("try", _word_stems("tries"))
        self.assertIn("service", _word_stems("services"))
        self.assertIn("model", _word_stems("models"))
        self.assertIn("watch", _word_stems("watches"))
        self.assertIn("go", _word_stems("goes"))
        self.assertIn("outperform", _word_stems("outperformed"))
        self.assertIn("release", _word_stems("released"))
        self.assertIn("stop", _word_stems("stopped"))
        self.assertIn("win", _word_stems("winning"))
        self.assertIn("step", _word_stems("steps"))
        self.assertEqual(_word_stems("ceo"), {"ceo"})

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

    def test_compare_items_ordinal_facts_need_comparative_context(self):
        # Run 38, end to end: a generic "first step" fact stays shared
        # while a comparative ordinal fact lands on its side — and the
        # semantic pass must not rescue the gated-out fact on the word
        # "first" alone (it shares nothing else with either side).
        facts = {
            "facts": [
                {"fact": "Gemini 4 is fast and cheap.", "source": "Gemini 4 speed"},
                {"fact": "Claude Opus writes careful code.", "source": "Claude Opus coding"},
                {"fact": "The first is faster.", "source": "AI news roundup"},
                {"fact": "The second costs less.", "source": "AI news roundup"},
                {"fact": "The first step is to install it.", "source": "AI news roundup"},
                {"fact": "Both support long context.", "source": "Both compared"},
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
        self.assertEqual((out["sideACount"], out["sideBCount"], out["sharedCount"]), (2, 2, 2))
        self.assertEqual(out["sideAFacts"][1]["fact"], "The first is faster.")
        self.assertEqual(out["sideBFacts"][1]["fact"], "The second costs less.")
        self.assertEqual(out["sharedFacts"][0]["fact"], "The first step is to install it.")
        self.assertEqual(out["sharedFacts"][1]["fact"], "Both support long context.")
        self.assertEqual(out["confidence"], 0.7)

    def test_compare_items_pointer_facts_stay_shared(self):
        # Run 39, end to end: the two limitation-(9) facts stay shared
        # through the whole sort — level 2 does not fire on them, and
        # the semantic pass must not rescue them on either path (local
        # vectors: near-zero sims; API: symmetric thin profiles score
        # them equally, zero margin — measured on the real embeddings).
        facts = {
            "facts": [
                {"fact": "Gemini 4 is fast and cheap.", "source": "Gemini 4 speed"},
                {"fact": "Claude Opus writes careful code.", "source": "Claude Opus coding"},
                {"fact": "The first is faster.", "source": "AI news roundup"},
                {"fact": "The second costs less.", "source": "AI news roundup"},
                {"fact": "The first step is to install it.", "source": "AI news roundup"},
                {"fact": "The first step needs more time.", "source": "AI news roundup"},
                {"fact": "The former CEO praised the tool.", "source": "AI news roundup"},
                {"fact": "Both support long context.", "source": "Both compared"},
            ],
            "factCount": 8,
        }
        for registry in (
            self.registry,
            _make_registry(
                self.tmp.name, search_fn=_canned_search(_CANNED_COMPARE), embed_fn=_fake_embed
            ),
        ):
            out = registry.default_handler(
                "compare_items",
                _threaded_input(
                    "Compare Gemini 4 with Claude Opus — sort the gathered facts by side",
                    {"extract_facts": facts},
                ),
            )
            self.assertEqual((out["sideACount"], out["sideBCount"], out["sharedCount"]), (2, 2, 4))
            self.assertEqual(
                [f["fact"] for f in out["sharedFacts"]],
                [
                    "The first step is to install it.",
                    "The first step needs more time.",
                    "The former CEO praised the tool.",
                    "Both support long context.",
                ],
            )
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
            ("a", "pronoun"),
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

    def test_semantic_profiles_scrub_frame_words(self):
        # Run 38: the comparison's own frame words are not side content.
        # The pointer is dropped, the content stays.
        self.assertEqual(_scrub_frame_words("The first is faster."), "is faster.")
        self.assertEqual(
            _scrub_frame_words("The latter writes careful code."), "writes careful code."
        )
        self.assertEqual(_scrub_frame_words("Gemini 4 is fast."), "Gemini 4 is fast.")
        self.assertEqual(
            _scrub_frame_words("The former CEO praised the tool."), "CEO praised the tool."
        )
        # A bare "former" without "the" is not a frame phrase — untouched.
        self.assertEqual(_scrub_frame_words("A former CEO praised it."), "A former CEO praised it.")
        # Profile tokens never carry the frame words, so the token guard
        # cannot pass on "first" alone.
        self.assertNotIn("first", _profile_tokens(["The first is faster."]))
        self.assertIn("faster", _profile_tokens(["The first is faster."]))
        self.assertNotIn("second", _profile_tokens(["The second costs less."]))
        self.assertNotIn("former", _profile_tokens(["The former is fast."]))
        # Run 39: a profile built from a single pronoun fact does NOT
        # exist any more — its content ("is faster.") is one word, and
        # on the API path a one-word profile misattributes (measured:
        # "The first step needs more time." lands on A, margin 0.052,
        # and "It is inexpensive." on B, margin 0.131). Two content
        # words are the minimum — and a pronoun fact is a bare predicate
        # after scrubbing ("is faster and cheaper." has two words but
        # no subject), so it cannot anchor a profile at all. A pronoun
        # fact may still JOIN a profile anchored on a subject-carrying
        # fact; a frame-only fact is not.
        self.assertIsNone(_side_profile(["The first is faster."]))
        self.assertIsNone(_side_profile(["The first is faster and cheaper."]))
        self.assertIsNotNone(
            _side_profile(["Gemini 4 is fast and cheap.", "The first is faster."])
        )
        self.assertIsNone(_side_profile(["The first."]))
        self.assertIsNone(_side_profile(["The latter."]))

    def test_semantic_side_does_not_reattribute_gated_ordinal(self):
        # Run 38, the measured leak: before the scrub, a 1-fact profile
        # from "The first is faster." re-attributed "The first step is
        # to install it." to side A (local sim 0.60, margin 0.31) — the
        # level-2 gate undone by the semantic pass on the word "first"
        # alone. With the frame words scrubbed it honestly stays shared.
        prof_a = _side_profile(["The first is faster."])
        prof_b = _side_profile(["The second costs less."])
        tok_a = _profile_tokens(["The first is faster."])
        tok_b = _profile_tokens(["The second costs less."])
        self.assertEqual(
            _semantic_side("The first step is to install it.", prof_a, prof_b, tok_a, tok_b),
            "shared",
        )
        # And the gate's rescue path still works: a gated-out ordinal
        # fact whose CONTENT matches a side lands there semantically.
        prof_a2 = _side_profile(["Gemini 4 is fast and cheap.", "The first is faster."])
        prof_b2 = _side_profile(["Claude Opus writes careful code.", "The second costs less."])
        tok_a2 = _profile_tokens(["Gemini 4 is fast and cheap.", "The first is faster."])
        tok_b2 = _profile_tokens(["Claude Opus writes careful code.", "The second costs less."])
        self.assertEqual(
            _semantic_side("The first writes careful code.", prof_a2, prof_b2, tok_a2, tok_b2),
            "b",
        )

    def test_semantic_side_thin_profile_is_no_evidence(self):
        # Run 39, measured against the real API: a side whose only
        # attributed fact is a pronoun fact has a one-word profile
        # ("The first is faster." -> "is faster." -> {"faster"}), and
        # dense vectors with a one-word profile are noise, not signal —
        # "The first step needs more time." lands on side A (margin
        # 0.052) and "It is inexpensive." on side B (margin 0.131),
        # both past the 0.04 bar. Worse, a two-word pronoun profile is
        # no better: "is faster and cheaper." vs "costs less." still
        # lands the CEO fact on A (margin 0.041) and fails to place
        # "It is inexpensive." at all (margin 0.008). So a profile
        # needs a subject-carrying fact (``_has_subject``) AND at least
        # _MIN_PROFILE_TOKENS distinctive words — either rule alone
        # leaves a leak. With no profile the side scores 0.0 and its
        # facts honestly stay shared (on the API path the caller falls
        # back to local, which fails closed the same way).
        self.assertEqual(_MIN_PROFILE_TOKENS, 2)
        # Bare predicates (scrubbed pronoun facts) have no subject.
        self.assertFalse(_has_subject("is faster."))
        self.assertFalse(_has_subject("writes careful code."))
        self.assertFalse(_has_subject("costs less."))
        self.assertFalse(_has_subject("is faster and cheaper."))
        self.assertFalse(_has_subject(""))
        # Subject-carrying facts keep theirs, pronoun or not.
        self.assertTrue(_has_subject("Gemini 4 is fast and cheap."))
        self.assertTrue(_has_subject("It is fast and cheap."))
        self.assertTrue(_has_subject("The tool is fast."))
        self.assertIsNone(_side_profile(["The first is faster."]))
        self.assertIsNone(_side_profile(["The first is faster."], _fake_embed))
        self.assertIsNone(_side_profile(["The second costs less."]))
        self.assertIsNone(_side_profile(["The first is faster and cheaper."]))
        self.assertIsNotNone(_side_profile(["Gemini 4 is fast and cheap."]))
        self.assertIsNotNone(_side_profile(["Gemini 4 is fast and cheap."], _fake_embed))
        self.assertIsNotNone(
            _side_profile(["Gemini 4 is fast and cheap.", "The first is faster."])
        )
        # With thin profiles on both sides there is no evidence to
        # match against: the leak facts stay shared instead of landing
        # on A, local path and API path alike.
        prof_a = _side_profile(["The first is faster."])
        prof_b = _side_profile(["The second costs less."])
        tok_a = _profile_tokens(["The first is faster."])
        tok_b = _profile_tokens(["The second costs less."])
        for kwargs in (
            {},
            dict(
                embed_fn=_fake_embed,
                min_sim=_API_SEMANTIC_MIN_SIM,
                margin=_API_SEMANTIC_MARGIN,
            ),
        ):
            self.assertEqual(
                _semantic_side("The first step needs more time.", prof_a, prof_b, tok_a, tok_b, **kwargs),
                "shared",
            )
            self.assertEqual(
                _semantic_side("The former CEO praised the tool.", prof_a, prof_b, tok_a, tok_b, **kwargs),
                "shared",
            )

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


    # ---- Run 37: API-embedding semantic level ----

    def _api_profiles(self):
        prof_a = _side_profile(["Gemini 4 is fast and cheap."], _fake_embed)
        prof_b = _side_profile(["Claude Opus writes careful code."], _fake_embed)
        tok_a = _profile_tokens(["Gemini 4 is fast and cheap."])
        tok_b = _profile_tokens(["Claude Opus writes careful code."])
        return prof_a, prof_b, tok_a, tok_b

    def _api_facts(self):
        return {
            "facts": [
                {"fact": "Gemini 4 is fast and cheap.", "source": "Gemini 4 speed"},
                {"fact": "Claude Opus writes careful code.", "source": "Claude Opus coding"},
                {"fact": "It is inexpensive.", "source": "AI benchmark notes"},
                {"fact": "It reviews its own output carefully.", "source": "AI benchmark notes"},
                {"fact": "It does something.", "source": "AI benchmark notes"},
            ],
            "factCount": 5,
        }

    def _run_compare(self, registry):
        return registry.default_handler(
            "compare_items",
            _threaded_input(
                "Compare Gemini 4 with Claude Opus — sort the gathered facts by side",
                {"extract_facts": self._api_facts()},
            ),
        )

    def test_semantic_side_api_units(self):
        prof_a, prof_b, tok_a, tok_b = self._api_profiles()
        self.assertIsNotNone(prof_a)
        self.assertIsNotNone(prof_b)
        api = dict(
            embed_fn=_fake_embed,
            min_sim=_API_SEMANTIC_MIN_SIM,
            margin=_API_SEMANTIC_MARGIN,
        )
        # Synonym of "cheap" — no shared word with side A, so the local
        # path leaves it shared; the API path attributes it.
        self.assertEqual(
            _semantic_side("It is inexpensive.", prof_a, prof_b, tok_a, tok_b, **api), "a"
        )
        self.assertEqual(_semantic_side("It is inexpensive.", prof_a, prof_b, tok_a, tok_b), "shared")
        # Stem of "careful" — same story on side B.
        self.assertEqual(
            _semantic_side("It reviews its own output carefully.", prof_a, prof_b, tok_a, tok_b, **api),
            "b",
        )
        self.assertEqual(
            _semantic_side("It reviews its own output carefully.", prof_a, prof_b, tok_a, tok_b),
            "shared",
        )
        # Neutral wording: equal sims, zero margin — shared on both paths.
        self.assertEqual(
            _semantic_side("It does something.", prof_a, prof_b, tok_a, tok_b, **api), "shared"
        )
        # Margin gate on the API scale: 0.72 vs 0.69 is a 0.026 margin,
        # under the 0.04 bar.
        self.assertEqual(
            _semantic_side("It is somewhat fast.", prof_a, prof_b, tok_a, tok_b, **api), "shared"
        )
        # Similarity floor on the API scale: winner sim 0.4 is under
        # 0.50 even though the margin (0.1) would pass.
        self.assertEqual(
            _semantic_side("It mentions the sky.", prof_a, prof_b, tok_a, tok_b, **api), "shared"
        )
        # A fact the embedder cannot embed stays shared, never guessed.
        self.assertEqual(
            _semantic_side(
                "It is inexpensive.",
                prof_a,
                prof_b,
                tok_a,
                tok_b,
                embed_fn=lambda text: None,
                min_sim=_API_SEMANTIC_MIN_SIM,
                margin=_API_SEMANTIC_MARGIN,
            ),
            "shared",
        )
        # No profiles at all: nothing is attributed, API path or not.
        self.assertEqual(
            _semantic_side("It is inexpensive.", None, None, set(), set(), **api), "shared"
        )

    def test_side_profile_api(self):
        self.assertIsNotNone(_side_profile(["Gemini 4 is fast and cheap."], _fake_embed))
        # Any fact failing to embed fails the whole profile, so the
        # caller falls back to local vectors instead of scoring a side.
        self.assertIsNone(_side_profile(["Gemini 4 is fast and cheap."], lambda text: None))
        self.assertIsNone(_side_profile([], _fake_embed))
        self.assertIsNone(_side_profile(["   "], _fake_embed))
        # Ragged vectors from a buggy embedder: no profile, not a crash.
        self.assertIsNone(
            _side_profile(["a", "b"], lambda t: [1.0, 0.0] if t == "a" else [1.0])
        )

    def test_compare_items_api_synonym_and_stem(self):
        api_registry = _make_registry(
            self.tmp.name, search_fn=_canned_search(_CANNED_COMPARE_API), embed_fn=_fake_embed
        )
        out = self._run_compare(api_registry)
        self.assertEqual((out["sideACount"], out["sideBCount"], out["sharedCount"]), (2, 2, 1))
        self.assertEqual(out["sideAFacts"][1]["fact"], "It is inexpensive.")
        self.assertEqual(out["sideBFacts"][1]["fact"], "It reviews its own output carefully.")
        self.assertEqual(out["sharedFacts"][0]["fact"], "It does something.")
        self.assertEqual(out["confidence"], 0.7)
        # Same facts, no embedder: the local path cannot see synonyms or
        # stems, so both stay shared — the API level is what places them.
        out_local = self._run_compare(self.registry)
        self.assertEqual(
            (out_local["sideACount"], out_local["sideBCount"], out_local["sharedCount"]), (1, 1, 3)
        )
        self.assertEqual(
            [f["fact"] for f in out_local["sharedFacts"]],
            ["It is inexpensive.", "It reviews its own output carefully.", "It does something."],
        )

    def test_compare_items_api_failure_falls_back_to_local(self):
        # The embedder fails for every text: the whole semantic pass
        # falls back to the local vectors, so the result is exactly the
        # local one — no half-API profile, no crash.
        dead_registry = _make_registry(
            self.tmp.name,
            search_fn=_canned_search(_CANNED_COMPARE_API),
            embed_fn=lambda text: None,
        )
        out = self._run_compare(dead_registry)
        self.assertEqual((out["sideACount"], out["sideBCount"], out["sharedCount"]), (1, 1, 3))
        self.assertEqual(
            [f["fact"] for f in out["sharedFacts"]],
            ["It is inexpensive.", "It reviews its own output carefully.", "It does something."],
        )

    def test_compare_items_api_fact_failure_stays_shared(self):
        # Profiles embed fine, but one fact fails: that fact stays
        # shared while the others still get their API attribution.
        def flaky_embed(text):
            if (text or "").strip() == "It is inexpensive.":
                return None
            return _fake_embed(text)

        registry = _make_registry(
            self.tmp.name, search_fn=_canned_search(_CANNED_COMPARE_API), embed_fn=flaky_embed
        )
        out = self._run_compare(registry)
        self.assertEqual((out["sideACount"], out["sideBCount"], out["sharedCount"]), (1, 2, 2))
        self.assertEqual(out["sideBFacts"][1]["fact"], "It reviews its own output carefully.")
        self.assertIn("It is inexpensive.", [f["fact"] for f in out["sharedFacts"]])

    def test_compare_goal_api_end_to_end(self):
        api_registry = _make_registry(
            self.tmp.name, search_fn=_canned_search(_CANNED_COMPARE_API), embed_fn=_fake_embed
        )
        planner = _make_planner()
        report = planner.plan_goal(
            "compare Gemini 4 with Claude Opus", default_handler=api_registry.default_handler
        )
        self.assertEqual(report["status"], "completed")
        compared = report["results"]["compare_items"]
        self.assertEqual(
            (compared["sideACount"], compared["sideBCount"], compared["sharedCount"]), (2, 2, 1)
        )
        summary = report["results"]["present_comparison"]["summary"]
        self.assertIn("It is inexpensive.", summary)
        self.assertIn("It reviews its own output carefully.", summary)

    # ---- Run 40: object-pointer semantic rescue ----

    def test_scrub_pointer_clause_units(self):
        # Trailing clause, with and without a comma, with and without
        # a final period; the preceder goes with the pointer.
        self.assertEqual(_scrub_pointer_clause("It is cheap, unlike the latter."), "It is cheap")
        self.assertEqual(_scrub_pointer_clause("It costs less than the former."), "It costs less")
        self.assertEqual(_scrub_pointer_clause("It is cheap unlike the latter"), "It is cheap")
        self.assertEqual(
            _scrub_pointer_clause("It is cheap, unlike the latter model."), "It is cheap"
        )
        # Leading clause.
        self.assertEqual(_scrub_pointer_clause("Unlike the latter, it is cheap."), "it is cheap.")
        self.assertEqual(
            _scrub_pointer_clause("Compared with the former, it is fast."), "it is fast."
        )
        # The other preceder shapes.
        self.assertEqual(
            _scrub_pointer_clause("It is fast, in contrast to the latter."), "It is fast"
        )
        self.assertEqual(
            _scrub_pointer_clause("It is fast, as opposed to the former."), "It is fast"
        )
        self.assertEqual(_scrub_pointer_clause("It is fast, versus the latter."), "It is fast")
        # Run 46: "in place of" / "in lieu of" clauses scrub the same
        # way, trailing and leading — the semantic pass scores only
        # the claim about the subject.
        self.assertEqual(
            _scrub_pointer_clause("It is cheap, in place of the latter."), "It is cheap"
        )
        self.assertEqual(
            _scrub_pointer_clause("In place of the latter, it is cheap."), "it is cheap."
        )
        self.assertEqual(
            _scrub_pointer_clause("It is cheap, in lieu of the former."), "It is cheap"
        )
        self.assertEqual(
            _scrub_pointer_clause("In lieu of the former, it is cheap."), "it is cheap."
        )
        # Run 47: "in preference to" clauses scrub the same way,
        # trailing and leading.
        self.assertEqual(
            _scrub_pointer_clause("It is cheap, in preference to the latter."), "It is cheap"
        )
        self.assertEqual(
            _scrub_pointer_clause("In preference to the latter, it is cheap."), "it is cheap."
        )
        self.assertEqual(
            _scrub_pointer_clause("It is cheap, in preference to the former."), "It is cheap"
        )
        self.assertEqual(
            _scrub_pointer_clause("In preference to the former, it is cheap."), "it is cheap."
        )
        # A mid-sentence "in preference to" clause is NOT stripped —
        # fail closed.
        self.assertEqual(
            _scrub_pointer_clause("It is cheap, in preference to the latter, and fast."),
            "It is cheap, in preference to the latter, and fast.",
        )
        # A bare "in preference to" clause leaves nothing meaningful:
        # the original comes back, so the fact degrades to the old
        # behaviour.
        self.assertEqual(
            _scrub_pointer_clause("In preference to the latter."), "In preference to the latter."
        )
        # Run 48: "in favour of" / "in favor of" clauses scrub the
        # same way, trailing and leading, both spellings.
        self.assertEqual(
            _scrub_pointer_clause("It is cheap, in favour of the latter."), "It is cheap"
        )
        self.assertEqual(
            _scrub_pointer_clause("In favour of the latter, it is cheap."), "it is cheap."
        )
        self.assertEqual(
            _scrub_pointer_clause("It is cheap, in favor of the former."), "It is cheap"
        )
        self.assertEqual(
            _scrub_pointer_clause("In favor of the former, it is cheap."), "it is cheap."
        )
        # A mid-sentence "in favour of" clause is NOT stripped — fail closed.
        self.assertEqual(
            _scrub_pointer_clause("It is cheap, in favour of the latter, and fast."),
            "It is cheap, in favour of the latter, and fast.",
        )
        # A bare "in favour of" clause leaves nothing meaningful: the
        # original comes back, so the fact degrades to the old behaviour.
        self.assertEqual(
            _scrub_pointer_clause("In favour of the latter."), "In favour of the latter."
        )
        # Run 49: "as opposed to" clauses scrub the same way, trailing
        # and leading (the clause preceder already wrote the phrase
        # out in full before this run — the scrub needed no change).
        self.assertEqual(
            _scrub_pointer_clause("It is cheap, as opposed to the latter."), "It is cheap"
        )
        self.assertEqual(
            _scrub_pointer_clause("As opposed to the latter, it is cheap."), "it is cheap."
        )
        # A mid-sentence "as opposed to" clause is NOT stripped — fail closed.
        self.assertEqual(
            _scrub_pointer_clause("It is cheap, as opposed to the latter, and fast."),
            "It is cheap, as opposed to the latter, and fast.",
        )
        # A bare "as opposed to" clause leaves nothing meaningful: the
        # original comes back, so the fact degrades to the old behaviour.
        self.assertEqual(
            _scrub_pointer_clause("As opposed to the latter."), "As opposed to the latter."
        )
        # Run 51: "in comparison to" / "in comparison with" clauses
        # scrub the same way, trailing and leading, both prepositions
        # — and this one is load-bearing, not a pin: before this run
        # the scrub returned these facts unchanged (probe-measured).
        self.assertEqual(
            _scrub_pointer_clause("It is cheap, in comparison to the latter."), "It is cheap"
        )
        self.assertEqual(
            _scrub_pointer_clause("In comparison to the latter, it is cheap."), "it is cheap."
        )
        self.assertEqual(
            _scrub_pointer_clause("It is cheap, in comparison with the former."), "It is cheap"
        )
        self.assertEqual(
            _scrub_pointer_clause("In comparison with the former, it is cheap."), "it is cheap."
        )
        # A mid-sentence "in comparison to" clause is NOT stripped — fail closed.
        self.assertEqual(
            _scrub_pointer_clause("It is cheap, in comparison to the latter, and fast."),
            "It is cheap, in comparison to the latter, and fast.",
        )
        # A bare "in comparison to" clause leaves nothing meaningful:
        # the original comes back, so the fact degrades to the old
        # behaviour.
        self.assertEqual(
            _scrub_pointer_clause("In comparison to the latter."),
            "In comparison to the latter.",
        )
        # Run 52: "in contrast with" clauses scrub the same way —
        # the "with" sibling Run 50 never added; before this run the
        # scrub returned these facts unchanged (probe-measured).
        self.assertEqual(
            _scrub_pointer_clause("It is cheap, in contrast with the latter."), "It is cheap"
        )
        self.assertEqual(
            _scrub_pointer_clause("In contrast with the latter, it is cheap."), "it is cheap."
        )
        self.assertEqual(
            _scrub_pointer_clause("It is cheap, in contrast with the former."), "It is cheap"
        )
        self.assertEqual(
            _scrub_pointer_clause("In contrast with the former, it is cheap."), "it is cheap."
        )
        # A mid-sentence "in contrast with" clause is NOT stripped — fail closed.
        self.assertEqual(
            _scrub_pointer_clause("It is cheap, in contrast with the latter, and fast."),
            "It is cheap, in contrast with the latter, and fast.",
        )
        # A bare "in contrast with" clause leaves nothing meaningful:
        # the original comes back, so the fact degrades to the old
        # behaviour.
        self.assertEqual(
            _scrub_pointer_clause("In contrast with the latter."),
            "In contrast with the latter.",
        )
        # A mid-sentence "in place of" clause is NOT stripped — fail closed.
        self.assertEqual(
            _scrub_pointer_clause("It is cheap, in place of the latter, and fast."),
            "It is cheap, in place of the latter, and fast.",
        )
        # A bare "in place of" clause leaves nothing meaningful: the
        # original comes back, so the fact degrades to the old behaviour.
        self.assertEqual(
            _scrub_pointer_clause("In place of the latter."), "In place of the latter."
        )
        # A mid-sentence clause is NOT stripped — fail closed.
        self.assertEqual(
            _scrub_pointer_clause("It is cheap, unlike the latter, and fast."),
            "It is cheap, unlike the latter, and fast.",
        )
        # A bare pointer clause leaves nothing meaningful: the original
        # comes back, so the fact degrades to the old behaviour.
        self.assertEqual(_scrub_pointer_clause("Unlike the latter."), "Unlike the latter.")
        self.assertEqual(_scrub_pointer_clause("Than the former."), "Than the former.")
        # No pointer clause: untouched — including the gated-out
        # ordinal fact, whose frame words must stay (Run 38 leak).
        self.assertEqual(
            _scrub_pointer_clause("The first step needs more time."),
            "The first step needs more time.",
        )
        self.assertEqual(_scrub_pointer_clause("It is fast and cheap."), "It is fast and cheap.")

    def test_object_pointer_side_units(self):
        a, b = "Gemini 4", "Claude Opus"
        self.assertEqual(_object_pointer_side("It is cheap, unlike the latter.", a, b), "b")
        self.assertEqual(_object_pointer_side("It costs less than the former.", a, b), "a")
        self.assertEqual(_object_pointer_side("It is fast, unlike the first.", a, b), "a")
        # Run 46: the "in place of" / "in lieu of" object pointer is
        # an exclusion the same way.
        self.assertEqual(_object_pointer_side("It is cheap, in place of the latter.", a, b), "b")
        self.assertEqual(_object_pointer_side("It is cheap, in lieu of the former.", a, b), "a")
        # Run 47: the "in preference to" object pointer is an
        # exclusion the same way.
        self.assertEqual(_object_pointer_side("It is cheap, in preference to the latter.", a, b), "b")
        self.assertEqual(_object_pointer_side("It is cheap, in preference to the former.", a, b), "a")
        # Run 48: the "in favour of" / "in favor of" object pointer is
        # an exclusion the same way, both spellings.
        self.assertEqual(_object_pointer_side("It is cheap, in favour of the latter.", a, b), "b")
        self.assertEqual(_object_pointer_side("It is cheap, in favour of the former.", a, b), "a")
        self.assertEqual(_object_pointer_side("It is cheap, in favor of the latter.", a, b), "b")
        self.assertEqual(_object_pointer_side("It is cheap, in favor of the former.", a, b), "a")
        # Run 49: the "as opposed to" object pointer is an exclusion
        # the same way — it already was before this run (the latter's
        # kind was already "preceded" via "opposed"), pinned so the
        # level-2 change cannot silently break it.
        self.assertEqual(_object_pointer_side("It is cheap, as opposed to the latter.", a, b), "b")
        self.assertEqual(_object_pointer_side("It is cheap, as opposed to the former.", a, b), "a")
        # Run 50: the "in contrast to" object pointer is an exclusion
        # the same way — it already was before this run (the latter's
        # kind was already "preceded" via "contrast", and the clause
        # scrub already wrote the phrase out in full), pinned so the
        # level-2 change cannot silently break it.
        self.assertEqual(_object_pointer_side("It is cheap, in contrast to the latter.", a, b), "b")
        self.assertEqual(_object_pointer_side("It is cheap, in contrast to the former.", a, b), "a")
        # Run 51: the "in comparison to" / "in comparison with"
        # object pointer is an exclusion the same way — and this one
        # is load-bearing, not a pin: before this run the latter was
        # no object pointer at all ("comparison" is no preceder) and
        # the scrub did not write the phrase out, so the exclusion
        # returned "" (probe-measured).
        self.assertEqual(_object_pointer_side("It is cheap, in comparison to the latter.", a, b), "b")
        self.assertEqual(_object_pointer_side("It is cheap, in comparison to the former.", a, b), "a")
        self.assertEqual(_object_pointer_side("It is cheap, in comparison with the latter.", a, b), "b")
        self.assertEqual(_object_pointer_side("It is cheap, in comparison with the former.", a, b), "a")
        # Run 52: the "in contrast with" object pointer is an
        # exclusion the same way — the kind already was "preceded"
        # via "contrast", so this pins the scrub half: before this
        # run the clause was not written out (probe-measured).
        self.assertEqual(_object_pointer_side("It is cheap, in contrast with the latter.", a, b), "b")
        self.assertEqual(_object_pointer_side("It is cheap, in contrast with the former.", a, b), "a")
        # A subject pointer is not an object pointer, even with an
        # object pointer in the same fact — level 2 owns those.
        self.assertEqual(_object_pointer_side("The former is faster than the latter.", a, b), "")
        self.assertEqual(_object_pointer_side("The former is faster.", a, b), "")
        # Two object pointers: ambiguous, no exclusion.
        self.assertEqual(
            _object_pointer_side("It is cheap, unlike the former, unlike the latter.", a, b),
            "",
        )
        # A role noun after the pointer is not a pointer at a side.
        self.assertEqual(_object_pointer_side("The former CEO praised the tool.", a, b), "")
        # An ordinal object needs comparative context.
        self.assertEqual(_object_pointer_side("It costs less than the first.", a, b), "a")
        self.assertEqual(_object_pointer_side("The first step is to install it.", a, b), "")
        # No pointer at all.
        self.assertEqual(_object_pointer_side("It is fast and cheap.", a, b), "")

    def test_semantic_side_object_pointer_exclusion(self):
        prof_a, prof_b, tok_a, tok_b = self._api_profiles()
        api = dict(
            embed_fn=_fake_embed,
            min_sim=_API_SEMANTIC_MIN_SIM,
            margin=_API_SEMANTIC_MARGIN,
        )
        # The headline case (Run 39 limitation (9)): "It is cheap,
        # unlike the latter." stayed shared on the API path (margin
        # 0.024) because the pointer phrase pulled the vector toward
        # side B. Clause-scrubbed it is "It is cheap." and lands on A.
        self.assertEqual(
            _semantic_side(
                "It is cheap, unlike the latter.", prof_a, prof_b, tok_a, tok_b, exclude="b", **api
            ),
            "a",
        )
        # The exclusion is what flips the ambiguous twin: without it
        # the "cheap" content wins for side A; with "not A" from the
        # pointer it lands on B, which is what the sentence means.
        self.assertEqual(
            _semantic_side("It is cheap, unlike the former.", prof_a, prof_b, tok_a, tok_b, **api),
            "a",
        )
        self.assertEqual(
            _semantic_side(
                "It is cheap, unlike the former.", prof_a, prof_b, tok_a, tok_b, exclude="a", **api
            ),
            "b",
        )
        # Leading-clause form.
        self.assertEqual(
            _semantic_side(
                "Unlike the latter, it is cheap.", prof_a, prof_b, tok_a, tok_b, exclude="b", **api
            ),
            "a",
        )
        # An excluded winner with a runner-up below the floor stays
        # shared — the pointer alone is not evidence without content.
        self.assertEqual(
            _semantic_side(
                "It mentions the sky, unlike the former.",
                prof_a,
                prof_b,
                tok_a,
                tok_b,
                exclude="a",
                **api,
            ),
            "shared",
        )
        # Local path: the exclusion still needs the token guard, so a
        # runner-up with no shared word stays shared (fail closed,
        # like the synonym cases on the local path).
        prof_a2, prof_b2, tok_a2, tok_b2 = self._semantic_profiles()
        self.assertEqual(
            _semantic_side(
                "It is cheap, unlike the former.", prof_a2, prof_b2, tok_a2, tok_b2, exclude="a"
            ),
            "shared",
        )
        # ...but a local runner-up WITH shared vocabulary does land.
        self.assertEqual(
            _semantic_side(
                "It is cheap, unlike the latter.", prof_a2, prof_b2, tok_a2, tok_b2, exclude="b"
            ),
            "a",
        )

    def test_compare_items_unknown_verb_pointer_facts(self):
        # Run 41, end to end: a pointer followed by a verb the list
        # does not know lands on its side through the structural rule
        # (the word after the pointer takes "the other" / a pointer as
        # its object) — no embedder needed, level 2 attributes it
        # before the semantic pass ever sees it.
        facts = {
            "facts": [
                {"fact": "Gemini 4 is fast and cheap.", "source": "Gemini 4 speed"},
                {"fact": "Claude Opus writes careful code.", "source": "Claude Opus coding"},
                {"fact": "The latter outshines the other.", "source": "AI news roundup"},
                {"fact": "The former trounces the latter.", "source": "AI news roundup"},
                {"fact": "It does something.", "source": "AI news roundup"},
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
        self.assertEqual((out["sideACount"], out["sideBCount"], out["sharedCount"]), (2, 2, 1))
        self.assertEqual(out["sideAFacts"][1]["fact"], "The former trounces the latter.")
        self.assertEqual(out["sideBFacts"][1]["fact"], "The latter outshines the other.")
        self.assertEqual(out["sharedFacts"][0]["fact"], "It does something.")
        self.assertEqual(out["confidence"], 0.7)

    def test_compare_items_adverb_pointer_facts(self):
        # Run 42, end to end: a pointer with an adverb (or two) before
        # its follower lands on its side through level 2 — no embedder
        # needed. (The three-adverb fail-closed case is pinned at unit
        # level only: end to end, the semantic pass may still rescue
        # such a fact on its content, which is by design.)
        facts = {
            "facts": [
                {"fact": "Gemini 4 is fast and cheap.", "source": "Gemini 4 speed"},
                {"fact": "Claude Opus writes careful code.", "source": "Claude Opus coding"},
                {"fact": "The latter clearly outshines the other.", "source": "AI news roundup"},
                {"fact": "The former really is faster.", "source": "AI news roundup"},
                {"fact": "It does something.", "source": "AI news roundup"},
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
        self.assertEqual((out["sideACount"], out["sideBCount"], out["sharedCount"]), (2, 2, 1))
        self.assertEqual(out["sideAFacts"][1]["fact"], "The former really is faster.")
        self.assertEqual(out["sideBFacts"][1]["fact"], "The latter clearly outshines the other.")
        self.assertEqual(out["sharedFacts"][0]["fact"], "It does something.")
        self.assertEqual(out["confidence"], 0.7)

    def test_compare_items_unknown_adverb_pointer_facts(self):
        # Run 43, end to end: a pointer with an adverb the curated list
        # does not know ("unambiguously", "undeniably") before its
        # follower lands on its side through level 2 — no embedder
        # needed. (The "-ly"-noun fail-closed cases are pinned at unit
        # level only: end to end, the semantic pass may still rescue
        # such a fact on its content, which is by design.)
        facts = {
            "facts": [
                {"fact": "Gemini 4 is fast and cheap.", "source": "Gemini 4 speed"},
                {"fact": "Claude Opus writes careful code.", "source": "Claude Opus coding"},
                {"fact": "The latter unambiguously outshines the other.", "source": "AI news roundup"},
                {"fact": "The former undeniably is faster.", "source": "AI news roundup"},
                {"fact": "It does something.", "source": "AI news roundup"},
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
        self.assertEqual((out["sideACount"], out["sideBCount"], out["sharedCount"]), (2, 2, 1))
        self.assertEqual(out["sideAFacts"][1]["fact"], "The former undeniably is faster.")
        self.assertEqual(out["sideBFacts"][1]["fact"], "The latter unambiguously outshines the other.")
        self.assertEqual(out["sharedFacts"][0]["fact"], "It does something.")
        self.assertEqual(out["confidence"], 0.7)

    def test_compare_items_non_ly_adverb_pointer_facts(self):
        # Run 44, end to end: a pointer with a non-"-ly" adverb the
        # curated list did not know ("outright", "already") before its
        # follower lands on its side through level 2 — no embedder
        # needed. (The "rather than" / "instead of" contrast cases
        # have their own end-to-end test since Run 45, below.)
        facts = {
            "facts": [
                {"fact": "Gemini 4 is fast and cheap.", "source": "Gemini 4 speed"},
                {"fact": "Claude Opus writes careful code.", "source": "Claude Opus coding"},
                {"fact": "The latter outright outshines the other.", "source": "AI news roundup"},
                {"fact": "The former already is faster.", "source": "AI news roundup"},
                {"fact": "It does something.", "source": "AI news roundup"},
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
        self.assertEqual((out["sideACount"], out["sideBCount"], out["sharedCount"]), (2, 2, 1))
        self.assertEqual(out["sideAFacts"][1]["fact"], "The former already is faster.")
        self.assertEqual(out["sideBFacts"][1]["fact"], "The latter outright outshines the other.")
        self.assertEqual(out["sharedFacts"][0]["fact"], "It does something.")
        self.assertEqual(out["confidence"], 0.7)

    def test_compare_items_contrast_pointer_facts(self):
        # Run 45, end to end: a subject pointer plus a contrast
        # object pointer ("rather than" / "instead of") lands on the
        # subject's side through level 2 — no embedder needed. Before
        # Run 45 these facts stayed shared (the object pointer
        # misread the clause verb as its own subject).
        facts = {
            "facts": [
                {"fact": "Gemini 4 is fast and cheap.", "source": "Gemini 4 speed"},
                {"fact": "Claude Opus writes careful code.", "source": "Claude Opus coding"},
                {"fact": "The former rather than the latter wins.", "source": "AI news roundup"},
                {"fact": "The latter instead of the former wins.", "source": "AI news roundup"},
                {"fact": "It does something.", "source": "AI news roundup"},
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
        self.assertEqual((out["sideACount"], out["sideBCount"], out["sharedCount"]), (2, 2, 1))
        self.assertEqual(out["sideAFacts"][1]["fact"], "The former rather than the latter wins.")
        self.assertEqual(out["sideBFacts"][1]["fact"], "The latter instead of the former wins.")
        self.assertEqual(out["sharedFacts"][0]["fact"], "It does something.")
        self.assertEqual(out["confidence"], 0.7)

    def test_compare_items_in_place_of_pointer_facts(self):
        # Run 46, end to end: a subject pointer plus an "in place of"
        # / "in lieu of" object pointer lands on the subject's side
        # through level 2 — no embedder needed. Before Run 46 these
        # facts landed on the WRONG side (the object pointer misread
        # the clause verb as its own subject).
        facts = {
            "facts": [
                {"fact": "Gemini 4 is fast and cheap.", "source": "Gemini 4 speed"},
                {"fact": "Claude Opus writes careful code.", "source": "Claude Opus coding"},
                {"fact": "The former in place of the latter wins.", "source": "AI news roundup"},
                {"fact": "The latter in lieu of the former wins.", "source": "AI news roundup"},
                {"fact": "It does something.", "source": "AI news roundup"},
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
        self.assertEqual((out["sideACount"], out["sideBCount"], out["sharedCount"]), (2, 2, 1))
        self.assertEqual(out["sideAFacts"][1]["fact"], "The former in place of the latter wins.")
        self.assertEqual(out["sideBFacts"][1]["fact"], "The latter in lieu of the former wins.")
        self.assertEqual(out["sharedFacts"][0]["fact"], "It does something.")
        self.assertEqual(out["confidence"], 0.7)

    def test_compare_items_in_preference_to_pointer_facts(self):
        # Run 47, end to end: a subject pointer plus an "in preference
        # to" object pointer lands on the subject's side through
        # level 2 — no embedder needed. Before Run 47 these facts
        # landed on the WRONG side (the object pointer misread the
        # clause verb as its own subject, probe-measured).
        facts = {
            "facts": [
                {"fact": "Gemini 4 is fast and cheap.", "source": "Gemini 4 speed"},
                {"fact": "Claude Opus writes careful code.", "source": "Claude Opus coding"},
                {"fact": "The former in preference to the latter wins.", "source": "AI news roundup"},
                {"fact": "The latter in preference to the former wins.", "source": "AI news roundup"},
                {"fact": "It does something.", "source": "AI news roundup"},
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
        self.assertEqual((out["sideACount"], out["sideBCount"], out["sharedCount"]), (2, 2, 1))
        self.assertEqual(out["sideAFacts"][1]["fact"], "The former in preference to the latter wins.")
        self.assertEqual(out["sideBFacts"][1]["fact"], "The latter in preference to the former wins.")
        self.assertEqual(out["sharedFacts"][0]["fact"], "It does something.")
        self.assertEqual(out["confidence"], 0.7)

    def test_compare_items_in_favour_of_pointer_facts(self):
        # Run 48, end to end: a subject pointer plus an "in favour of"
        # / "in favor of" object pointer lands on the subject's side
        # through level 2 — no embedder needed. Before Run 48 these
        # facts landed on the WRONG side (the object pointer misread
        # the clause verb as its own subject, probe-measured).
        facts = {
            "facts": [
                {"fact": "Gemini 4 is fast and cheap.", "source": "Gemini 4 speed"},
                {"fact": "Claude Opus writes careful code.", "source": "Claude Opus coding"},
                {"fact": "The former in favour of the latter wins.", "source": "AI news roundup"},
                {"fact": "The latter in favor of the former wins.", "source": "AI news roundup"},
                {"fact": "It does something.", "source": "AI news roundup"},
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
        self.assertEqual((out["sideACount"], out["sideBCount"], out["sharedCount"]), (2, 2, 1))
        self.assertEqual(out["sideAFacts"][1]["fact"], "The former in favour of the latter wins.")
        self.assertEqual(out["sideBFacts"][1]["fact"], "The latter in favor of the former wins.")
        self.assertEqual(out["sharedFacts"][0]["fact"], "It does something.")
        self.assertEqual(out["confidence"], 0.7)

    def test_compare_items_as_opposed_to_pointer_facts(self):
        # Run 49, end to end: a subject pointer plus an "as opposed
        # to" object pointer lands on the subject's side through
        # level 2 — no embedder needed. Before Run 49 these facts
        # stayed shared (the object pointer was already the object,
        # but the subject pointer read nothing, probe-measured).
        facts = {
            "facts": [
                {"fact": "Gemini 4 is fast and cheap.", "source": "Gemini 4 speed"},
                {"fact": "Claude Opus writes careful code.", "source": "Claude Opus coding"},
                {"fact": "The former as opposed to the latter wins.", "source": "AI news roundup"},
                {"fact": "The latter as opposed to the former wins.", "source": "AI news roundup"},
                {"fact": "It does something.", "source": "AI news roundup"},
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
        self.assertEqual((out["sideACount"], out["sideBCount"], out["sharedCount"]), (2, 2, 1))
        self.assertEqual(out["sideAFacts"][1]["fact"], "The former as opposed to the latter wins.")
        self.assertEqual(out["sideBFacts"][1]["fact"], "The latter as opposed to the former wins.")
        self.assertEqual(out["sharedFacts"][0]["fact"], "It does something.")
        self.assertEqual(out["confidence"], 0.7)

    def test_compare_items_in_contrast_to_pointer_facts(self):
        # Run 50, end to end: a subject pointer plus an "in contrast
        # to" object pointer lands on the subject's side through
        # level 2 — no embedder needed. Before Run 50 these facts
        # stayed shared (the object pointer was already the object,
        # but the subject pointer read nothing, probe-measured).
        facts = {
            "facts": [
                {"fact": "Gemini 4 is fast and cheap.", "source": "Gemini 4 speed"},
                {"fact": "Claude Opus writes careful code.", "source": "Claude Opus coding"},
                {"fact": "The former in contrast to the latter wins.", "source": "AI news roundup"},
                {"fact": "The latter in contrast to the former wins.", "source": "AI news roundup"},
                {"fact": "It does something.", "source": "AI news roundup"},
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
        self.assertEqual((out["sideACount"], out["sideBCount"], out["sharedCount"]), (2, 2, 1))
        self.assertEqual(out["sideAFacts"][1]["fact"], "The former in contrast to the latter wins.")
        self.assertEqual(out["sideBFacts"][1]["fact"], "The latter in contrast to the former wins.")
        self.assertEqual(out["sharedFacts"][0]["fact"], "It does something.")
        self.assertEqual(out["confidence"], 0.7)

    def test_compare_items_in_comparison_to_with_pointer_facts(self):
        # Run 51, end to end: a subject pointer plus an "in
        # comparison to/with" object pointer lands on the subject's
        # side through level 2 — no embedder needed. Before Run 51
        # these facts landed on the WRONG side (the object pointer
        # was not an object at all, and the subject pointer read
        # nothing, probe-measured).
        facts = {
            "facts": [
                {"fact": "Gemini 4 is fast and cheap.", "source": "Gemini 4 speed"},
                {"fact": "Claude Opus writes careful code.", "source": "Claude Opus coding"},
                {"fact": "The former in comparison to the latter wins.", "source": "AI news roundup"},
                {"fact": "The latter in comparison with the former wins.", "source": "AI news roundup"},
                {"fact": "It does something.", "source": "AI news roundup"},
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
        self.assertEqual((out["sideACount"], out["sideBCount"], out["sharedCount"]), (2, 2, 1))
        self.assertEqual(out["sideAFacts"][1]["fact"], "The former in comparison to the latter wins.")
        self.assertEqual(out["sideBFacts"][1]["fact"], "The latter in comparison with the former wins.")
        self.assertEqual(out["sharedFacts"][0]["fact"], "It does something.")
        self.assertEqual(out["confidence"], 0.7)

    def test_compare_items_contrasts_with_pointer_facts(self):
        # Run 52, end to end: a subject pointer plus a
        # prepositional-object pointer lands on the subject's side
        # through level 2 — no embedder needed. Before Run 52 the
        # "contrasts with" fact stayed shared and the trailing-verb
        # variant landed on the WRONG side (probe-measured).
        facts = {
            "facts": [
                {"fact": "Gemini 4 is fast and cheap.", "source": "Gemini 4 speed"},
                {"fact": "Claude Opus writes careful code.", "source": "Claude Opus coding"},
                {"fact": "The former contrasts with the latter wins.", "source": "AI news roundup"},
                {"fact": "The latter differs from the former wins.", "source": "AI news roundup"},
                {"fact": "It does something.", "source": "AI news roundup"},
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
        self.assertEqual((out["sideACount"], out["sideBCount"], out["sharedCount"]), (2, 2, 1))
        self.assertEqual(out["sideAFacts"][1]["fact"], "The former contrasts with the latter wins.")
        self.assertEqual(out["sideBFacts"][1]["fact"], "The latter differs from the former wins.")
        self.assertEqual(out["sharedFacts"][0]["fact"], "It does something.")
        self.assertEqual(out["confidence"], 0.7)

    def test_compare_items_fronted_dative_pointer_facts(self):
        # Run 53, end to end: a fronted dative with a leading word
        # lands on its side through level 2 — no embedder needed.
        # Before Run 53 both dative facts stayed shared
        # (probe-measured).
        facts = {
            "facts": [
                {"fact": "Gemini 4 is fast and cheap.", "source": "Gemini 4 speed"},
                {"fact": "Claude Opus writes careful code.", "source": "Claude Opus coding"},
                {"fact": "And to the latter belongs the prize.", "source": "AI news roundup"},
                {"fact": "But to the former belongs the prize.", "source": "AI news roundup"},
                {"fact": "It does something.", "source": "AI news roundup"},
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
        self.assertEqual((out["sideACount"], out["sideBCount"], out["sharedCount"]), (2, 2, 1))
        self.assertEqual(out["sideAFacts"][1]["fact"], "But to the former belongs the prize.")
        self.assertEqual(out["sideBFacts"][1]["fact"], "And to the latter belongs the prize.")
        self.assertEqual(out["sharedFacts"][0]["fact"], "It does something.")
        self.assertEqual(out["confidence"], 0.7)

    def test_compare_items_fronted_with_pointer_facts(self):
        # Run 54, end to end: a fronted "with" phrase with a leading
        # word lands on its side through level 2 — no embedder
        # needed. Before Run 54 both facts stayed shared
        # (probe-measured).
        facts = {
            "facts": [
                {"fact": "Gemini 4 is fast and cheap.", "source": "Gemini 4 speed"},
                {"fact": "Claude Opus writes careful code.", "source": "Claude Opus coding"},
                {"fact": "And with the latter comes the prize.", "source": "AI news roundup"},
                {"fact": "But with the former comes the prize.", "source": "AI news roundup"},
                {"fact": "It does something.", "source": "AI news roundup"},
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
        self.assertEqual((out["sideACount"], out["sideBCount"], out["sharedCount"]), (2, 2, 1))
        self.assertEqual(out["sideAFacts"][1]["fact"], "But with the former comes the prize.")
        self.assertEqual(out["sideBFacts"][1]["fact"], "And with the latter comes the prize.")
        self.assertEqual(out["sharedFacts"][0]["fact"], "It does something.")
        self.assertEqual(out["confidence"], 0.7)

    def test_compare_items_fronted_with_residual_pointer_facts(self):
        # Run 55, end to end: the residual edges — a bare-noun
        # object ("comes victory") and an unknown verb ("outshines
        # the prize") in a fronted "with" phrase — land on their
        # sides through level 2, no embedder needed. Before Run 55
        # both facts stayed shared (probe-measured).
        facts = {
            "facts": [
                {"fact": "Gemini 4 is fast and cheap.", "source": "Gemini 4 speed"},
                {"fact": "Claude Opus writes careful code.", "source": "Claude Opus coding"},
                {"fact": "And with the latter comes victory.", "source": "AI news roundup"},
                {"fact": "But with the former outshines the prize.", "source": "AI news roundup"},
                {"fact": "It does something.", "source": "AI news roundup"},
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
        self.assertEqual((out["sideACount"], out["sideBCount"], out["sharedCount"]), (2, 2, 1))
        self.assertEqual(out["sideAFacts"][1]["fact"], "But with the former outshines the prize.")
        self.assertEqual(out["sideBFacts"][1]["fact"], "And with the latter comes victory.")
        self.assertEqual(out["sharedFacts"][0]["fact"], "It does something.")
        self.assertEqual(out["confidence"], 0.7)

    def test_compare_items_fronted_with_close_guard_facts(self):
        # Run 56, end to end: a lead-in plus a pause comma — and a
        # lead-in plus a parenthetical contrast — in a fronted
        # "with" phrase land on their sides through level 2, no
        # embedder needed. Before Run 56 both facts stayed shared
        # (probe-measured). The repair fact stays shared: its verb
        # belongs to the former, not the latter.
        facts = {
            "facts": [
                {"fact": "Gemini 4 is fast and cheap.", "source": "Gemini 4 speed"},
                {"fact": "Claude Opus writes careful code.", "source": "Claude Opus coding"},
                {
                    "fact": "In the end, with the latter, comes the prize.",
                    "source": "AI news roundup",
                },
                {
                    "fact": "Note: with the former, unlike the latter, comes the prize.",
                    "source": "AI news roundup",
                },
                {
                    "fact": "The former, and with the latter, wins the prize.",
                    "source": "AI news roundup",
                },
                {"fact": "It does something.", "source": "AI news roundup"},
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
        self.assertEqual((out["sideACount"], out["sideBCount"], out["sharedCount"]), (3, 2, 1))
        self.assertEqual(
            out["sideAFacts"][1]["fact"],
            "Note: with the former, unlike the latter, comes the prize.",
        )
        self.assertEqual(
            out["sideAFacts"][2]["fact"],
            "The former, and with the latter, wins the prize.",
        )
        self.assertEqual(
            out["sideBFacts"][1]["fact"], "In the end, with the latter, comes the prize."
        )
        self.assertEqual(out["sharedFacts"][0]["fact"], "It does something.")
        self.assertEqual(out["confidence"], 0.7)

    def test_compare_items_fronted_with_shape_marker_pointer_facts(self):
        # Run 61, end to end: an ordinal in a fronted "with" phrase
        # whose verb the old marker could not name ("outshines"),
        # and one whose adverb it could not spell ("quite"), land
        # on their sides through level 2, no embedder needed.
        # Before Run 61 both facts stayed shared (probe-measured).
        facts = {
            "facts": [
                {"fact": "Gemini 4 is fast and cheap.", "source": "Gemini 4 speed"},
                {"fact": "Claude Opus writes careful code.", "source": "Claude Opus coding"},
                {"fact": "And with the second outshines the prize.", "source": "AI news roundup"},
                {"fact": "And with the first quite follows the prize.", "source": "AI news roundup"},
                {"fact": "It does something.", "source": "AI news roundup"},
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
        self.assertEqual((out["sideACount"], out["sideBCount"], out["sharedCount"]), (2, 2, 1))
        self.assertEqual(out["sideAFacts"][1]["fact"], "And with the first quite follows the prize.")
        self.assertEqual(out["sideBFacts"][1]["fact"], "And with the second outshines the prize.")
        self.assertEqual(out["sharedFacts"][0]["fact"], "It does something.")
        self.assertEqual(out["confidence"], 0.7)

    def test_fact_side_fronted_with_verb_comma(self):
        # Run 62: a pause comma (or semicolon) after the verb is a
        # joint of the fronted-"with" shape — "And with the second
        # outshines, the prize." stayed shared (Run 61 residual,
        # probe-measured: kind "verb", context False — the marker
        # was the only gap), while the pronoun twin already landed
        # on its side. The pin in
        # test_fact_side_fronted_with_shape_marker flips with it.
        # Unknown verbs, both directions, article object:
        for verb in ("outshines", "eclipses", "trounces", "dwarfs", "surpasses"):
            self.assertEqual(
                _fact_side(
                    f"And with the second {verb}, the prize.", "Gemini 4", "Claude Opus"
                ),
                "b",
            )
            self.assertEqual(
                _fact_side(
                    f"And with the first {verb}, the prize.", "Gemini 4", "Claude Opus"
                ),
                "a",
            )
        self.assertEqual(
            _fact_side_detail(
                "And with the second outshines, the prize.", "Gemini 4", "Claude Opus"
            ),
            ("b", "pronoun"),
        )
        # Listed verbs read the same way:
        for verb in ("comes", "follows", "arrives"):
            self.assertEqual(
                _fact_side(
                    f"And with the second {verb}, the prize.", "Gemini 4", "Claude Opus"
                ),
                "b",
            )
            self.assertEqual(
                _fact_side(
                    f"And with the first {verb}, the prize.", "Gemini 4", "Claude Opus"
                ),
                "a",
            )
        # Bare-noun object, both directions:
        for noun in ("victory", "success", "glory"):
            self.assertEqual(
                _fact_side(
                    f"And with the second outshines, {noun}.", "Gemini 4", "Claude Opus"
                ),
                "b",
            )
            self.assertEqual(
                _fact_side(
                    f"And with the first outshines, {noun}.", "Gemini 4", "Claude Opus"
                ),
                "a",
            )
        self.assertEqual(
            _fact_side(
                "And with the second comes, victory.", "Gemini 4", "Claude Opus"
            ),
            "b",
        )
        # Indefinite articles, and "the other" as the object:
        for article in ("a prize", "an award", "the other"):
            self.assertEqual(
                _fact_side(
                    f"And with the second outshines, {article}.", "Gemini 4", "Claude Opus"
                ),
                "b",
            )
        # A semicolon after the verb, and a comma before a
        # post-verb adverb (with and without its own comma):
        self.assertEqual(
            _fact_side(
                "And with the second outshines; the prize.", "Gemini 4", "Claude Opus"
            ),
            "b",
        )
        self.assertEqual(
            _fact_side(
                "And with the second outshines; clearly the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "b",
        )
        self.assertEqual(
            _fact_side(
                "And with the second outshines, clearly the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "b",
        )
        self.assertEqual(
            _fact_side(
                "And with the second outshines, clearly, the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "b",
        )
        self.assertEqual(
            _fact_side(
                "And with the second outshines, clearly victory.",
                "Gemini 4",
                "Claude Opus",
            ),
            "b",
        )
        # A pre-verb adverb with the comma after the verb:
        self.assertEqual(
            _fact_side(
                "And with the second quite outshines, the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "b",
        )
        # All 13 leaders, both directions:
        for leader in (
            "And", "But", "So", "Then", "Now", "Well", "Also", "Yet",
            "However", "Still", "Even", "Just", "Only",
        ):
            self.assertEqual(
                _fact_side(
                    f"{leader} with the second outshines, the prize.",
                    "Gemini 4",
                    "Claude Opus",
                ),
                "b",
            )
            self.assertEqual(
                _fact_side(
                    f"{leader} with the first outshines, the prize.",
                    "Gemini 4",
                    "Claude Opus",
                ),
                "a",
            )
        # Punctuation lead-ins, and an unattributed first clause:
        for lead_in in ("In the end,", "Note:", "After the break,"):
            self.assertEqual(
                _fact_side(
                    f"{lead_in} with the second outshines, the prize.",
                    "Gemini 4",
                    "Claude Opus",
                ),
                "b",
            )
        self.assertEqual(
            _fact_side(
                "It is cheap, and with the second outshines, the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "b",
        )
        # Two clauses, two subjects — shared-"both", the Run 53 way:
        self.assertEqual(
            _fact_side(
                "The former wins, and with the second outshines, the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "shared",
        )
        # A comma after the verb also ends the accompaniment clause,
        # so a second pointer after it reads as its own subject —
        # shared-"both", where the no-comma twin reads "b" via the
        # verb+object shape (pre-existing, stash-verified):
        self.assertEqual(
            _fact_side(
                "And with the second comes, the first wins.",
                "Gemini 4",
                "Claude Opus",
            ),
            "shared",
        )
        # A second clause about a non-pointer subject reads the
        # same way "the prize is won" already did (Run 61):
        self.assertEqual(
            _fact_side(
                "And with the second walks, the dog barks.", "Gemini 4", "Claude Opus"
            ),
            "b",
        )
        self.assertEqual(
            _fact_side(
                "And with the second runs, the race is over.", "Gemini 4", "Claude Opus"
            ),
            "b",
        )
        # The kind gate still does the attributing — everything it
        # fails closed on stays shared: a noun in the verb slot,
        # a denylist word, a homograph bare object (the article
        # disambiguates it), the three-adverb cap, a double comma:
        for noun in ("CEO", "model"):
            self.assertEqual(
                _fact_side(
                    f"And with the second {noun}, wins the prize.",
                    "Gemini 4",
                    "Claude Opus",
                ),
                "shared",
            )
        for word in sorted(_FRONTED_ACCOMPANIMENT_NON_NOUNS):
            self.assertEqual(
                _fact_side(
                    f"And with the second outshines, {word}.",
                    "Gemini 4",
                    "Claude Opus",
                ),
                "shared",
            )
        for word in ("change", "help", "praise", "support"):
            self.assertEqual(
                _fact_side(
                    f"And with the second outshines, {word}.", "Gemini 4", "Claude Opus"
                ),
                "shared",
            )
            self.assertEqual(
                _fact_side(
                    f"And with the second outshines, the {word}.",
                    "Gemini 4",
                    "Claude Opus",
                ),
                "b",
            )
        self.assertEqual(
            _fact_side(
                "And with the second very clearly quite outshines, the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "shared",
        )
        self.assertEqual(
            _fact_side(
                "And with the second outshines,, the prize.", "Gemini 4", "Claude Opus"
            ),
            "shared",
        )
        # A parenthetical after the verb IS read through now —
        # Run 63: the kind gate skips "[preceder] the <pointer>"
        # between the verb and its object, the way the pre-verb
        # skip already did (Run 54). The Run 62 residual pin
        # flips shared → "b" (deliberate change).
        self.assertEqual(
            _fact_side(
                "And with the second outshines, unlike the former, the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "b",
        )
        # The old guards still hold behind the new joint: a
        # relative clause, a mid-clause "with the ordinal", a plain
        # sequence fact, and a dislocated subject:
        self.assertEqual(
            _fact_side(
                "The guide ships with the first, appears in the index.",
                "Gemini 4",
                "Claude Opus",
            ),
            "shared",
        )
        self.assertEqual(
            _fact_side(
                "The box comes with the first, contains the manual.",
                "Gemini 4",
                "Claude Opus",
            ),
            "shared",
        )
        self.assertEqual(
            _fact_side(
                "The first step comes with the setup.", "Gemini 4", "Claude Opus"
            ),
            "shared",
        )
        self.assertEqual(
            _fact_side(
                "And with the second, the first wins the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "a",
        )

    def test_fact_side_fronted_with_post_verb_parenthetical(self):
        # Run 63: a parenthetical contrast between the verb and its
        # object is read through — "And with the second outshines,
        # unlike the former, the prize." stayed shared (Run 62
        # residual, probe-measured: kind "preceded" — the
        # accompaniment check saw "unlike" where the object should
        # be), while the pre-verb twin already landed on its side.
        # Unknown verbs, both directions, article object:
        for verb in ("outshines", "eclipses", "trounces", "dwarfs", "surpasses"):
            self.assertEqual(
                _fact_side(
                    f"And with the second {verb}, unlike the former, the prize.",
                    "Gemini 4",
                    "Claude Opus",
                ),
                "b",
            )
            self.assertEqual(
                _fact_side(
                    f"And with the first {verb}, unlike the latter, the prize.",
                    "Gemini 4",
                    "Claude Opus",
                ),
                "a",
            )
        self.assertEqual(
            _fact_side_detail(
                "And with the second outshines, unlike the former, the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            ("b", "pronoun"),
        )
        # Pronoun pointers read the same way:
        for pointer, side in (("latter", "b"), ("former", "a")):
            other = "former" if pointer == "latter" else "latter"
            self.assertEqual(
                _fact_side(
                    f"And with the {pointer} outshines, unlike the {other}, the prize.",
                    "Gemini 4",
                    "Claude Opus",
                ),
                side,
            )
        # Listed verbs, and a second preceder head ("than" — the
        # pre-verb skip reads it too, probe-measured):
        for verb in ("comes", "follows", "arrives"):
            self.assertEqual(
                _fact_side(
                    f"And with the second {verb}, unlike the former, the prize.",
                    "Gemini 4",
                    "Claude Opus",
                ),
                "b",
            )
        self.assertEqual(
            _fact_side(
                "And with the second outshines, than the former, the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "b",
        )
        # Bare-noun object, both directions, and indefinite articles:
        for noun in ("victory", "success", "glory"):
            self.assertEqual(
                _fact_side(
                    f"And with the second outshines, unlike the former, {noun}.",
                    "Gemini 4",
                    "Claude Opus",
                ),
                "b",
            )
            self.assertEqual(
                _fact_side(
                    f"And with the first outshines, unlike the latter, {noun}.",
                    "Gemini 4",
                    "Claude Opus",
                ),
                "a",
            )
        for article in ("a prize", "an award", "the other"):
            self.assertEqual(
                _fact_side(
                    f"And with the second outshines, unlike the former, {article}.",
                    "Gemini 4",
                    "Claude Opus",
                ),
                "b",
            )
        # A semicolon after the verb, and an adverb on either side
        # of the parenthetical (with and without its own comma):
        self.assertEqual(
            _fact_side(
                "And with the second outshines; unlike the former, the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "b",
        )
        self.assertEqual(
            _fact_side(
                "And with the second outshines, clearly, unlike the former, the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "b",
        )
        self.assertEqual(
            _fact_side(
                "And with the second outshines, unlike the former, clearly the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "b",
        )
        self.assertEqual(
            _fact_side(
                "And with the second outshines, unlike the former, clearly, the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "b",
        )
        self.assertEqual(
            _fact_side(
                "And with the second outshines, unlike the former, clearly victory.",
                "Gemini 4",
                "Claude Opus",
            ),
            "b",
        )
        # A pre-verb adverb with the post-verb parenthetical, and
        # two adverbs split across it:
        self.assertEqual(
            _fact_side(
                "And with the second quite outshines, unlike the former, the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "b",
        )
        self.assertEqual(
            _fact_side(
                "And with the second outshines, clearly, unlike the former, quickly the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "b",
        )
        # All 13 leaders, both directions, and punctuation lead-ins:
        for lead_in in (
            "And", "But", "So", "Then", "Also", "Yet", "However",
            "Still", "Now", "Well", "Even", "Just", "Only",
        ):
            self.assertEqual(
                _fact_side(
                    f"{lead_in} with the second outshines, unlike the former, the prize.",
                    "Gemini 4",
                    "Claude Opus",
                ),
                "b",
                lead_in,
            )
            self.assertEqual(
                _fact_side(
                    f"{lead_in} with the first outshines, unlike the latter, the prize.",
                    "Gemini 4",
                    "Claude Opus",
                ),
                "a",
                lead_in,
            )
        self.assertEqual(
            _fact_side(
                "In the end, with the second outshines, unlike the former, the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "b",
        )
        self.assertEqual(
            _fact_side(
                "Note: with the second outshines, unlike the former, the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "b",
        )
        # Unattributed first clause — the second subject stands alone:
        self.assertEqual(
            _fact_side(
                "It is cheap, and with the second outshines, unlike the former, the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "b",
        )
        # A second pointer after the parenthetical reads as its own
        # subject — shared-"both", the Run 62 comma-ends-the-clause way:
        self.assertEqual(
            _fact_side(
                "And with the second outshines, unlike the former, the first wins.",
                "Gemini 4",
                "Claude Opus",
            ),
            "shared",
        )
        # The kind gate still does the attributing — everything it
        # fails closed on stays shared: a noun in the verb slot
        # with no article after it, a denylist word, a homograph
        # bare object (the article disambiguates it), the
        # three-adverb cap, a bare fragment, a parenthetical with
        # no pointer inside it, and a doubled parenthetical:
        for noun in ("CEO", "model"):
            self.assertEqual(
                _fact_side(
                    f"And with the second {noun}, unlike the former, wins the prize.",
                    "Gemini 4",
                    "Claude Opus",
                ),
                "shared",
            )
        for word in sorted(_FRONTED_ACCOMPANIMENT_NON_NOUNS):
            self.assertEqual(
                _fact_side(
                    f"And with the second outshines, unlike the former, {word}.",
                    "Gemini 4",
                    "Claude Opus",
                ),
                "shared",
            )
        for word in ("change", "help", "praise", "support"):
            self.assertEqual(
                _fact_side(
                    f"And with the second outshines, unlike the former, {word}.",
                    "Gemini 4",
                    "Claude Opus",
                ),
                "shared",
            )
            self.assertEqual(
                _fact_side(
                    f"And with the second outshines, unlike the former, the {word}.",
                    "Gemini 4",
                    "Claude Opus",
                ),
                "b",
            )
        self.assertEqual(
            _fact_side(
                "And with the second very clearly quite outshines, unlike the former, the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "shared",
        )
        self.assertEqual(
            _fact_side(
                "And with the second outshines, unlike the former.",
                "Gemini 4",
                "Claude Opus",
            ),
            "shared",
        )
        self.assertEqual(
            _fact_side(
                "And with the second outshines, unlike the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "shared",
        )
        self.assertEqual(
            _fact_side(
                "And with the second outshines, unlike the former, unlike the latter, the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "shared",
        )
        # The trade-off, pinned (Run 55 philosophy, one clause
        # further out): a noun in the verb slot followed by an
        # article object — even past a parenthetical — reads as a
        # verb, the same as "CEO the prize wins." without one.
        self.assertEqual(
            _fact_side(
                "And with the second CEO, unlike the former, the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "b",
        )
        # Run 64: the residuals above are now fixed — a multi-word
        # parenthetical phrase is skipped in both positions, and so
        # is "the other" (it names the other side either way). The
        # pre-verb twins land too (see the new Run 64 test).
        self.assertEqual(
            _fact_side(
                "And with the second outshines, unlike the other, the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "b",
        )
        for phrase in (
            "in contrast to the former",
            "as opposed to the former",
            "compared with the former",
            "in comparison with the former",
        ):
            self.assertEqual(
                _fact_side(
                    f"And with the second outshines, {phrase}, the prize.",
                    "Gemini 4",
                    "Claude Opus",
                ),
                "b",
                phrase,
            )
        # The old guards still hold behind the new skip: a relative
        # clause, a mid-clause "with the ordinal", a plain sequence
        # fact, a dislocated subject, and the garden-path comma +
        # adverb (the verb belongs to the earlier subject):
        self.assertEqual(
            _fact_side(
                "The guide ships with the first, appears in the index.",
                "Gemini 4",
                "Claude Opus",
            ),
            "shared",
        )
        self.assertEqual(
            _fact_side(
                "The box comes with the first, contains the manual.",
                "Gemini 4",
                "Claude Opus",
            ),
            "shared",
        )
        self.assertEqual(
            _fact_side(
                "The first step comes with the setup.", "Gemini 4", "Claude Opus"
            ),
            "shared",
        )
        self.assertEqual(
            _fact_side(
                "And with the second, the first wins the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "a",
        )
        self.assertEqual(
            _fact_side(
                "The former, with the latter, surprisingly, comes the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "a",
        )

    def test_compare_items_fronted_with_verb_comma_pointer_facts(self):
        # Run 62, end to end: an ordinal in a fronted "with" phrase
        # whose verb carries a pause comma lands on its side
        # through level 2, no embedder needed. Before Run 62 both
        # facts stayed shared (probe-measured).
        facts = {
            "facts": [
                {"fact": "Gemini 4 is fast and cheap.", "source": "Gemini 4 speed"},
                {"fact": "Claude Opus writes careful code.", "source": "Claude Opus coding"},
                {"fact": "And with the second outshines, the prize.", "source": "AI news roundup"},
                {"fact": "And with the first comes, victory.", "source": "AI news roundup"},
                {"fact": "It does something.", "source": "AI news roundup"},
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
        self.assertEqual((out["sideACount"], out["sideBCount"], out["sharedCount"]), (2, 2, 1))
        self.assertEqual(out["sideAFacts"][1]["fact"], "And with the first comes, victory.")
        self.assertEqual(out["sideBFacts"][1]["fact"], "And with the second outshines, the prize.")
        self.assertEqual(out["sharedFacts"][0]["fact"], "It does something.")
        self.assertEqual(out["confidence"], 0.7)

    def test_compare_items_fronted_with_post_verb_parenthetical_pointer_facts(self):
        # Run 63, end to end: an ordinal in a fronted "with" phrase
        # whose verb and object are split by a parenthetical
        # contrast lands on its side through level 2, no embedder
        # needed. Before Run 63 both facts stayed shared
        # (probe-measured).
        facts = {
            "facts": [
                {"fact": "Gemini 4 is fast and cheap.", "source": "Gemini 4 speed"},
                {"fact": "Claude Opus writes careful code.", "source": "Claude Opus coding"},
                {"fact": "And with the second outshines, unlike the former, the prize.", "source": "AI news roundup"},
                {"fact": "And with the first comes, unlike the latter, victory.", "source": "AI news roundup"},
                {"fact": "It does something.", "source": "AI news roundup"},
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
        self.assertEqual((out["sideACount"], out["sideBCount"], out["sharedCount"]), (2, 2, 1))
        self.assertEqual(out["sideAFacts"][1]["fact"], "And with the first comes, unlike the latter, victory.")
        self.assertEqual(out["sideBFacts"][1]["fact"], "And with the second outshines, unlike the former, the prize.")
        self.assertEqual(out["sharedFacts"][0]["fact"], "It does something.")
        self.assertEqual(out["confidence"], 0.7)

    def test_fact_side_fronted_with_multi_word_parenthetical(self):
        # Run 64: Run 63 limitation (9) — a multi-word parenthetical
        # phrase in a fronted "with" phrase stayed shared in both
        # positions ("And with the second outshines, in contrast to
        # the former, the prize." / "And with the latter, in contrast
        # to the former, comes the prize."), and so did "the other"
        # ("unlike the other"). One helper now skips the phrase in
        # both positions, in the kind gate and in the marker, so all
        # thirteen phrases land on their side, pronouns and ordinals.
        # The probe measured all of these shared before the change
        # (/tmp/probe_run64_multiword.py).
        _phrases_64 = (
            "in contrast to the former",
            "in contrast with the former",
            "in comparison to the former",
            "in comparison with the former",
            "as opposed to the former",
            "compared with the former",
            "compared to the former",
            "instead of the former",
            "in place of the former",
            "in lieu of the former",
            "in preference to the former",
            "in favour of the former",
            "in favor of the former",
        )
        for phrase in _phrases_64:
            # Post-verb, pronoun and ordinal, both directions.
            self.assertEqual(
                _fact_side(
                    f"And with the latter outshines, {phrase}, the prize.",
                    "Gemini 4",
                    "Claude Opus",
                ),
                "b",
                phrase,
            )
            self.assertEqual(
                _fact_side(
                    f"And with the first outshines, {phrase.replace('the former', 'the latter')}, the prize.",
                    "Gemini 4",
                    "Claude Opus",
                ),
                "a",
                phrase,
            )
            self.assertEqual(
                _fact_side(
                    f"And with the second outshines, {phrase}, the prize.",
                    "Gemini 4",
                    "Claude Opus",
                ),
                "b",
                phrase,
            )
            # Pre-verb, pronoun and ordinal, both directions.
            self.assertEqual(
                _fact_side(
                    f"And with the latter, {phrase}, comes the prize.",
                    "Gemini 4",
                    "Claude Opus",
                ),
                "b",
                phrase,
            )
            self.assertEqual(
                _fact_side(
                    f"And with the second, {phrase}, comes the prize.",
                    "Gemini 4",
                    "Claude Opus",
                ),
                "b",
                phrase,
            )
            self.assertEqual(
                _fact_side(
                    f"And with the first, {phrase.replace('the former', 'the latter')}, comes the prize.",
                    "Gemini 4",
                    "Claude Opus",
                ),
                "a",
                phrase,
            )
        # "the other" in the parenthetical, both positions, both
        # pointer kinds, singular and plural, and naming it through
        # a multi-word phrase.
        for pointer, side in (("latter", "b"), ("second", "b"), ("former", "a"), ("first", "a")):
            self.assertEqual(
                _fact_side(
                    f"And with the {pointer} outshines, unlike the other, the prize.",
                    "Gemini 4",
                    "Claude Opus",
                ),
                side,
            )
            self.assertEqual(
                _fact_side(
                    f"And with the {pointer}, unlike the other, comes the prize.",
                    "Gemini 4",
                    "Claude Opus",
                ),
                side,
            )
            self.assertEqual(
                _fact_side(
                    f"And with the {pointer} outshines, in contrast to the other, the prize.",
                    "Gemini 4",
                    "Claude Opus",
                ),
                side,
            )
        self.assertEqual(
            _fact_side(
                "And with the second outshines, unlike the others, the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "b",
        )
        # Bare-noun objects, adverb mixes and a listed verb read
        # through the phrase the same way.
        self.assertEqual(
            _fact_side(
                "And with the second outshines, in contrast to the former, victory.",
                "Gemini 4",
                "Claude Opus",
            ),
            "b",
        )
        self.assertEqual(
            _fact_side(
                "And with the second clearly outshines, in contrast to the former, the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "b",
        )
        self.assertEqual(
            _fact_side(
                "And with the second outshines, in contrast to the former, clearly the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "b",
        )
        self.assertEqual(
            _fact_side(
                "And with the second clearly, in contrast to the former, comes the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "b",
        )
        self.assertEqual(
            _fact_side(
                "And with the second, in contrast to the former, clearly comes the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "b",
        )
        self.assertEqual(
            _fact_side(
                "And with the second comes, in contrast to the former, the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "b",
        )
        # "the other" as the object after the phrase.
        self.assertEqual(
            _fact_side(
                "And with the second outshines, in contrast to the former, the other.",
                "Gemini 4",
                "Claude Opus",
            ),
            "b",
        )
        # Two-clause facts read both subjects now (the Run 53 way):
        # the two-clause form with a multi-word parenthetical went
        # A before this run (the latter misread as the object).
        self.assertEqual(
            _fact_side_detail(
                "The former wins, and with the latter, in contrast to the former, comes the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            ("shared", "both"),
        )
        # Two leaders and punctuation lead-ins read through too.
        self.assertEqual(
            _fact_side(
                "And so with the latter, in contrast to the former, comes the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "b",
        )
        self.assertEqual(
            _fact_side(
                "Note: with the latter, in contrast to the former, comes the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "b",
        )
        self.assertEqual(
            _fact_side(
                "In the end, with the second, in contrast to the first, comes the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "b",
        )
        # The close guard reads through the double parenthetical:
        # the verb after the contrast phrase belongs to the waiting
        # subject before "with", not to the pointer after it.
        self.assertEqual(
            _fact_side(
                "The former, and with the latter, in contrast to the former, wins the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "a",
        )
        self.assertEqual(
            _fact_side(
                "The former, with the latter, in contrast to the former, wins the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "a",
        )
        # "instead of" is an adverb too, so the phrase is tried
        # before the adverbs are skipped — the headline lands, and
        # a bare fragment or a "close behind" parenthetical still
        # fails closed instead of misreading "of" as the verb (that
        # misread was pre-existing: both stayed on B before this
        # run, probe-measured on the stash).
        self.assertEqual(
            _fact_side(
                "And with the second outshines, instead of the former, the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "b",
        )
        self.assertEqual(
            _fact_side(
                "And with the latter, instead of the former.",
                "Gemini 4",
                "Claude Opus",
            ),
            "shared",
        )
        self.assertEqual(
            _fact_side(
                "And with the latter, instead of the former, close behind.",
                "Gemini 4",
                "Claude Opus",
            ),
            "shared",
        )
        self.assertEqual(
            _fact_side(
                "And with the second outshines, instead of the former.",
                "Gemini 4",
                "Claude Opus",
            ),
            "shared",
        )
        # A doubled parenthetical still fails closed, in both
        # positions and for the multi-word head.
        self.assertEqual(
            _fact_side(
                "And with the second outshines, unlike the former, unlike the latter, the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "shared",
        )
        self.assertEqual(
            _fact_side(
                "And with the latter, unlike the former, unlike the latter, comes the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "shared",
        )
        self.assertEqual(
            _fact_side(
                "And with the second outshines, in contrast to the former, unlike the latter, the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "shared",
        )
        # The CEO trade-off, one clause further out, and the
        # no-article guard behind it.
        self.assertEqual(
            _fact_side(
                "And with the second CEO, in contrast to the former, the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "b",
        )
        self.assertEqual(
            _fact_side(
                "And with the second CEO, in contrast to the former, wins the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "shared",
        )
        # The forward forms read through the phrase too, and a
        # genuine comparison verb is never stolen by the skip.
        self.assertEqual(
            _fact_side("The former, instead of the latter, wins.", "Gemini 4", "Claude Opus"),
            "a",
        )
        self.assertEqual(
            _fact_side("The former, compared with the latter, wins.", "Gemini 4", "Claude Opus"),
            "a",
        )
        self.assertEqual(
            _fact_side("The former compared the latter.", "Gemini 4", "Claude Opus"),
            "a",
        )
        self.assertEqual(
            _fact_side("The former opposed the latter.", "Gemini 4", "Claude Opus"),
            "a",
        )
        # The old guards still hold behind the new skip: a relative
        # clause, a mid-clause "with the ordinal", a plain sequence
        # fact, a dislocated subject, and the garden-path comma +
        # adverb (the verb belongs to the earlier subject).
        self.assertEqual(
            _fact_side(
                "The guide ships with the first, appears in the index.",
                "Gemini 4",
                "Claude Opus",
            ),
            "shared",
        )
        self.assertEqual(
            _fact_side(
                "The box comes with the first, contains the manual.",
                "Gemini 4",
                "Claude Opus",
            ),
            "shared",
        )
        self.assertEqual(
            _fact_side(
                "The first step comes with the setup.", "Gemini 4", "Claude Opus"
            ),
            "shared",
        )
        self.assertEqual(
            _fact_side(
                "And with the second, the first wins the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "a",
        )
        self.assertEqual(
            _fact_side(
                "The former, with the latter, surprisingly, comes the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "a",
        )

    def test_fact_side_fronted_with_denylist_verb_last(self):
        # Run 65: Run 64 limitation (9) — the denylist sweep's one
        # exception. "last" is the only denylist word the verb list
        # also names, so "And with the latter last the prize."
        # landed on B while the other 85 denylist words failed
        # closed. The denylist is now checked before the verb list
        # in the verb slot, stem-aware for the overlap only, so the
        # whole sweep fails closed — base form and inflections
        # ("lasts"/"lasted"/"lasting") alike — while a genuine
        # transitive verb from a denylist stem ("cleans the prize")
        # still reads, and a genuine "last" ("lasts longer") still
        # reads through the ordinary pointer-verb path, which never
        # consults the verb slot.
        def kind(fact, word):
            m = re.search(r"\bthe\s+" + word + r"\b", fact.lower())
            self.assertIsNotNone(m, fact)
            return _pointer_use_kind(fact.lower(), m)

        # The overlap is exactly {"last"} — computed, not hardcoded.
        self.assertEqual(_FRONTED_ACCOMPANIMENT_DENYLIST_VERBS, {"last"})
        # The verb slot itself: the whole "last" family fails
        # closed, a genuine verb and a denylist stem's transitive
        # inflection still read.
        for form in ("last", "lasts", "lasted", "lasting"):
            self.assertFalse(_is_fronted_accompaniment_verb(form), form)
        self.assertTrue(_is_fronted_accompaniment_verb("comes"))
        self.assertTrue(_is_fronted_accompaniment_verb("cleans"))
        self.assertTrue(_is_fronted_accompaniment_verb("cleaned"))
        self.assertFalse(_is_fronted_accompaniment(["last", "the", "prize"]))
        self.assertFalse(_is_fronted_accompaniment(["lasts", "the", "prize"]))
        self.assertFalse(_is_fronted_accompaniment(["last", "victory"]))
        self.assertTrue(_is_fronted_accompaniment(["cleans", "the", "prize"]))
        # Kind + fact, both directions, base form and inflections.
        for form in ("last", "lasts", "lasted", "lasting"):
            self.assertEqual(
                kind(f"And with the latter {form} the prize.", "latter"),
                "preceded",
                form,
            )
            self.assertEqual(
                _fact_side(
                    f"And with the latter {form} the prize.",
                    "Gemini 4",
                    "Claude Opus",
                ),
                "shared",
                form,
            )
            self.assertEqual(
                _fact_side(
                    f"And with the former {form} the prize.",
                    "Gemini 4",
                    "Claude Opus",
                ),
                "shared",
                form,
            )
        self.assertEqual(
            kind("And with the latter last a prize.", "latter"), "preceded"
        )
        self.assertEqual(
            kind("And with the latter last victory.", "latter"), "preceded"
        )
        # The "cleans" guard, end to end: a denylist stem's
        # transitive verb still attributes its side.
        self.assertEqual(
            kind("And with the latter cleans the prize.", "latter"), "verb"
        )
        self.assertEqual(
            _fact_side(
                "And with the latter cleans the prize.", "Gemini 4", "Claude Opus"
            ),
            "b",
        )
        # Genuine "last" is untouched — it never goes through the
        # verb slot, so "lasts longer" still attributes its side.
        self.assertEqual(kind("The latter lasts longer.", "latter"), "verb")
        self.assertEqual(kind("The latter lasted longer.", "latter"), "verb")
        self.assertEqual(kind("The latter lasts the longest.", "latter"), "verb")
        self.assertEqual(
            _fact_side("The latter lasts longer.", "Gemini 4", "Claude Opus"), "b"
        )
        # "last week" in the fronted form: it landed on B before
        # this run only by accident (the gate read "last" as the
        # verb and "week" as its bare object, never reading
        # "wins") — the accident is fixed, not a regression, the
        # Run 64 way. The plain form still reads through the
        # ordinary path, which this change never touches.
        # Run 66 flips this pin deliberately: the time-adverbial
        # skip now reads "last week" as what it is, and "wins" as
        # the verb — the fact lands on B through the honest path,
        # not the accident.
        self.assertEqual(
            kind("And with the latter last week wins the prize.", "latter"),
            "verb",
        )
        self.assertEqual(
            _fact_side(
                "And with the latter last week wins the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "b",
        )
        self.assertEqual(
            kind("The latter last week wins the prize.", "latter"), "verb"
        )
        self.assertEqual(
            _fact_side(
                "The latter last week wins the prize.", "Gemini 4", "Claude Opus"
            ),
            "b",
        )

    def test_fact_side_fronted_with_time_adverbial(self):
        # Run 66: Run 65 limitation (9) — a time adverbial between
        # the pointer and its verb stayed shared in the fronted
        # "with" form ("And with the latter last week wins the
        # prize."), and in the plain form for every phrase but "last
        # week" (which only ever worked by accident). One helper
        # now skips the phrase before the verb slot is read, in the
        # fronted accompaniment and in the plain follower read, and
        # the marker carries the same slot — so the whole family
        # lands on its side, pronouns and ordinals. Probe-measured
        # shared before the change (/tmp/probe_run66_time_adverbial.py,
        # /tmp/probe_run66b_edges.py).
        def kind(fact, word):
            m = re.search(r"\bthe\s+" + word + r"\b", fact.lower())
            self.assertIsNotNone(m, fact)
            return _pointer_use_kind(fact.lower(), m)

        _two_word = (
            "last week", "next week", "this week", "last month",
            "next month", "last year", "this morning", "next evening",
            "last night", "this afternoon", "last Monday",
            "next Friday", "last time", "next time", "this time",
            "last weekend", "next weekend", "this weekend",
            "next day", "last day", "this day", "last fall",
            "next spring", "last summer", "next winter", "this spring",
        )
        for phrase in _two_word:
            # Pronouns, both directions, fact + kind.
            self.assertEqual(
                _fact_side(
                    f"And with the latter {phrase} wins the prize.",
                    "Gemini 4",
                    "Claude Opus",
                ),
                "b",
                phrase,
            )
            self.assertEqual(
                _fact_side(
                    f"And with the former {phrase} wins the prize.",
                    "Gemini 4",
                    "Claude Opus",
                ),
                "a",
                phrase,
            )
            self.assertEqual(
                kind(f"And with the latter {phrase} wins the prize.", "latter"),
                "verb",
                phrase,
            )
        _single_word = (
            "yesterday", "today", "tomorrow", "tonight", "soon",
            "late", "now", "then",
        )
        for word in _single_word:
            self.assertEqual(
                _fact_side(
                    f"And with the latter {word} wins the prize.",
                    "Gemini 4",
                    "Claude Opus",
                ),
                "b",
                word,
            )
            self.assertEqual(
                _fact_side(
                    f"And with the former {word} wins the prize.",
                    "Gemini 4",
                    "Claude Opus",
                ),
                "a",
                word,
            )
            self.assertEqual(
                kind(f"And with the latter {word} wins the prize.", "latter"),
                "verb",
                word,
            )
        # Ordinals: "wins" and "runs" both land (the marker carries
        # the time slot, so "runs" consults its ordinals the way
        # pronouns already did), "comes" too.
        for phrase in ("last week", "yesterday", "today"):
            for verb in ("wins", "runs", "comes"):
                self.assertEqual(
                    _fact_side(
                        f"And with the second {phrase} {verb} the prize.",
                        "Gemini 4",
                        "Claude Opus",
                    ),
                    "b",
                    f"{phrase} {verb}",
                )
                self.assertEqual(
                    _fact_side(
                        f"And with the first {phrase} {verb} the prize.",
                        "Gemini 4",
                        "Claude Opus",
                    ),
                    "a",
                    f"{phrase} {verb}",
                )
        # Adverb mixes, bare-noun object, listed + unknown verbs.
        self.assertEqual(
            _fact_side(
                "And with the latter last week clearly wins the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "b",
        )
        self.assertEqual(
            _fact_side(
                "And with the latter clearly last week wins the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "b",
        )
        self.assertEqual(
            _fact_side(
                "And with the latter last week wins victory.",
                "Gemini 4",
                "Claude Opus",
            ),
            "b",
        )
        self.assertEqual(
            _fact_side(
                "And with the latter last week comes the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "b",
        )
        self.assertEqual(
            _fact_side(
                "And with the latter last week outshines the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "b",
        )
        # Parenthetical on either side of the time phrase, a pause
        # comma after it, and the lead-in forms.
        self.assertEqual(
            _fact_side(
                "And with the latter, unlike the former, last week wins the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "b",
        )
        self.assertEqual(
            _fact_side(
                "And with the latter last week, unlike the former, wins the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "b",
        )
        self.assertEqual(
            _fact_side(
                "And with the latter last week, wins the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "b",
        )
        self.assertEqual(
            _fact_side(
                "In the end, with the latter last week wins the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "b",
        )
        self.assertEqual(
            _fact_side(
                "Note: with the latter last week wins the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "b",
        )
        # Stacked phrases ("last Monday morning"), and the garbled
        # stack (a time noun after a time phrase is still consumed
        # — the safe direction for input that is not real English).
        self.assertEqual(
            _fact_side(
                "And with the latter last Monday morning wins the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "b",
        )
        self.assertEqual(
            _fact_side(
                "And with the latter next Friday evening wins the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "b",
        )
        self.assertEqual(
            _fact_side(
                "And with the latter last week morning wins the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "b",
        )
        self.assertEqual(
            _fact_side(
                "And with the latter last Monday morning.",
                "Gemini 4",
                "Claude Opus",
            ),
            "shared",
        )
        # Helper units: the time phrase is skipped, a parenthetical
        # after it is re-tried once, adverbs after it are re-skipped;
        # a parenthetical at the head is the caller's job, not the
        # helper's.
        self.assertTrue(
            _is_fronted_accompaniment(["last", "week", "wins", "the", "prize"])
        )
        self.assertTrue(
            _is_fronted_accompaniment(["yesterday", "wins", "the", "prize"])
        )
        self.assertTrue(
            _is_fronted_accompaniment(
                ["last", "week", "clearly", "wins", "the", "prize"]
            )
        )
        self.assertTrue(
            _is_fronted_accompaniment(
                ["last", "week", "unlike", "the", "former", "wins", "the", "prize"]
            )
        )
        self.assertFalse(
            _is_fronted_accompaniment(
                ["unlike", "the", "former", "last", "week", "wins", "the", "prize"]
            )
        )
        self.assertFalse(_is_fronted_accompaniment(["last", "week", "wins"]))
        self.assertFalse(_is_fronted_accompaniment(["yesterday", "wins"]))
        # Leak controls: everything that failed closed before still
        # does — the Run 65 pin, the bare verb, the Run 52 repair,
        # the direct object, a noun in the verb slot with no
        # article after it, a non-time second word, the relative
        # clause.
        self.assertEqual(
            kind("And with the latter last the prize.", "latter"), "preceded"
        )
        self.assertEqual(
            _fact_side(
                "And with the latter last week the prize wins.",
                "Gemini 4",
                "Claude Opus",
            ),
            "shared",
        )
        self.assertEqual(
            _fact_side(
                "And with the latter last week wins.",
                "Gemini 4",
                "Claude Opus",
            ),
            "shared",
        )
        self.assertEqual(
            _fact_side(
                "It is cheap, and with the latter close behind.",
                "Gemini 4",
                "Claude Opus",
            ),
            "shared",
        )
        self.assertEqual(
            _fact_side(
                "And with the latter last week close behind.",
                "Gemini 4",
                "Claude Opus",
            ),
            "shared",
        )
        self.assertEqual(
            _fact_side(
                "The former beats the latter last week wins the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "a",
        )
        self.assertEqual(
            _fact_side(
                "And with the latter next week CEO wins the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "shared",
        )
        self.assertEqual(
            _fact_side(
                "And with the latter last chance wins the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "shared",
        )
        self.assertEqual(
            _fact_side(
                "And with the latter next model wins the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "shared",
        )
        self.assertEqual(
            _fact_side(
                "The guide ships with the first last week appears in the index.",
                "Gemini 4",
                "Claude Opus",
            ),
            "shared",
        )
        # The Run 55 trade-off, one clause further out: a noun in
        # the verb slot followed by an article object reads as a
        # verb ("CEO", "step"), while a "-ly" noun ("family") still
        # fails closed — the article check is what proves the slot.
        self.assertEqual(
            _fact_side(
                "And with the latter yesterday CEO the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "b",
        )
        self.assertEqual(
            _fact_side(
                "And with the latter yesterday step the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "b",
        )
        self.assertEqual(
            _fact_side(
                "And with the latter yesterday family the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "shared",
        )
        # A doubled parenthetical still fails closed past the one
        # re-try, fronted form.
        self.assertEqual(
            _fact_side(
                "And with the latter last week, unlike the former, unlike the latter, wins the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "shared",
        )

    def test_fact_side_fronted_with_second_clause(self):
        # Run 67: Run 66 limitation (9) — a second inverted clause
        # after the first verb stayed shared ("And with the second
        # outshines, in contrast to the first, comes the prize."):
        # the fronted accompaniment read the first verb and then
        # expected its object, but found a second verb instead.
        # The second verb + its object is a second clause about the
        # same pointer (its subject elided — the prize comes with
        # the pointer), so the fact now lands on its side, pronouns
        # and ordinals, both directions. The probe measured all of
        # these shared before the change
        # (/tmp/probe_run67_second_clause.py,
        # /tmp/probe_run67b_edges.py).
        _phrases_67 = (
            "in contrast to the former",
            "in contrast with the former",
            "in comparison to the former",
            "in comparison with the former",
            "as opposed to the former",
            "compared with the former",
            "compared to the former",
            "instead of the former",
            "in place of the former",
            "in lieu of the former",
            "in preference to the former",
            "in favour of the former",
            "in favor of the former",
        )
        for phrase in _phrases_67:
            # Post-verb, pronoun and ordinal, both directions.
            self.assertEqual(
                _fact_side(
                    f"And with the latter outshines, {phrase}, comes the prize.",
                    "Gemini 4",
                    "Claude Opus",
                ),
                "b",
                phrase,
            )
            self.assertEqual(
                _fact_side(
                    f"And with the first outshines, {phrase.replace('the former', 'the latter')}, comes the prize.",
                    "Gemini 4",
                    "Claude Opus",
                ),
                "a",
                phrase,
            )
            self.assertEqual(
                _fact_side(
                    f"And with the second outshines, {phrase}, comes the prize.",
                    "Gemini 4",
                    "Claude Opus",
                ),
                "b",
                phrase,
            )
            self.assertEqual(
                _fact_side(
                    f"And with the former outshines, {phrase.replace('the former', 'the latter')}, comes the prize.",
                    "Gemini 4",
                    "Claude Opus",
                ),
                "a",
                phrase,
            )
        # No parenthetical at all, and a listed first verb.
        for pointer, side in (("latter", "b"), ("former", "a"), ("second", "b"), ("first", "a")):
            self.assertEqual(
                _fact_side(
                    f"And with the {pointer} outshines, comes the prize.",
                    "Gemini 4",
                    "Claude Opus",
                ),
                side,
                pointer,
            )
            self.assertEqual(
                _fact_side(
                    f"And with the {pointer} wins, comes the prize.",
                    "Gemini 4",
                    "Claude Opus",
                ),
                side,
                pointer,
            )
        # The second verb itself: listed verbs, and a bare-noun
        # object after it ("comes victory" reads the way
        # "outshines victory" does).
        for verb2 in ("comes", "wins", "runs", "arrives", "follows"):
            self.assertEqual(
                _fact_side(
                    f"And with the second outshines, in contrast to the first, {verb2} the prize.",
                    "Gemini 4",
                    "Claude Opus",
                ),
                "b",
                verb2,
            )
        self.assertEqual(
            _fact_side(
                "And with the second outshines, in contrast to the first, comes victory.",
                "Gemini 4",
                "Claude Opus",
            ),
            "b",
        )
        # An unknown second verb already landed before this run by
        # reading as the first verb's bare object ("trounces" is
        # none of the things the gate knows) — the verdict is the
        # same, the path is the old one; only the listed-verb gap
        # is new here.
        self.assertEqual(
            _fact_side(
                "And with the second outshines, in contrast to the first, trounces the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "b",
        )
        # Adverbs on either side of the second verb, and a pause
        # comma after it (Run 62: a comma after the verb is a joint
        # of the shape).
        self.assertEqual(
            _fact_side(
                "And with the second clearly outshines, in contrast to the first, comes the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "b",
        )
        self.assertEqual(
            _fact_side(
                "And with the second outshines, in contrast to the first, clearly comes the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "b",
        )
        self.assertEqual(
            _fact_side(
                "And with the second outshines, in contrast to the first, comes clearly the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "b",
        )
        self.assertEqual(
            _fact_side(
                "And with the second outshines, in contrast to the first, comes, the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "b",
        )
        # Detail pins: the pointer is the subject, both directions.
        self.assertEqual(
            _fact_side_detail(
                "And with the second outshines, in contrast to the first, comes the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            ("b", "pronoun"),
        )
        self.assertEqual(
            _fact_side_detail(
                "And with the first outshines, in contrast to the second, comes the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            ("a", "pronoun"),
        )
        # The helper itself: a second clause reads, a bare second
        # verb and the denylist guards do not.
        self.assertTrue(
            _is_fronted_accompaniment(
                ["outshines", "in", "contrast", "to", "the", "first", "comes", "the", "prize"]
            )
        )
        self.assertTrue(
            _is_fronted_accompaniment(["outshines", "comes", "the", "prize"])
        )
        self.assertTrue(
            _is_fronted_accompaniment(
                ["wins", "in", "contrast", "to", "the", "first", "comes", "victory"]
            )
        )
        self.assertFalse(
            _is_fronted_accompaniment(
                ["outshines", "in", "contrast", "to", "the", "first", "comes"]
            )
        )
        self.assertFalse(
            _is_fronted_accompaniment(
                ["outshines", "in", "contrast", "to", "the", "first", "last", "the", "prize"]
            )
        )
        self.assertFalse(
            _is_fronted_accompaniment(
                ["outshines", "in", "contrast", "to", "the", "first", "comes", "home"]
            )
        )
        # Leak controls — all stay shared: a bare second verb, a
        # denylist word in the second slot (and its inflection), a
        # noun there, a denylist object after the second verb.
        self.assertEqual(
            _fact_side(
                "And with the second outshines, in contrast to the first, comes.",
                "Gemini 4",
                "Claude Opus",
            ),
            "shared",
        )
        self.assertEqual(
            _fact_side(
                "And with the second outshines, in contrast to the first, last the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "shared",
        )
        self.assertEqual(
            _fact_side(
                "And with the second outshines, in contrast to the first, lasts the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "shared",
        )
        self.assertEqual(
            _fact_side(
                "And with the second outshines, in contrast to the first, model wins the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "shared",
        )
        # "family" is the genuine noun in the second slot (a "-ly"
        # noun — excluded from the bare-noun check and the verb
        # check alike), so it fails closed.
        self.assertEqual(
            _fact_side(
                "And with the second outshines, in contrast to the first, family wins the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "shared",
        )
        # "CEO" in the second slot does NOT fail closed — but not
        # through the second clause: it reads as the first verb's
        # bare object ("outshines CEO", the Run 55 path), so the
        # fact lands on B before the second clause is ever reached.
        # "model" above is the one that proves the second slot,
        # because "model" is no bare object.
        self.assertEqual(
            _fact_side(
                "And with the second outshines, in contrast to the first, CEO wins the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "b",
        )
        # A past-tense first verb reads too: "trounced" carries an
        # "-ed" inflection, "came" is a listed verb.
        self.assertEqual(
            _fact_side(
                "And with the second trounced, comes the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "b",
        )
        self.assertEqual(
            _fact_side(
                "And with the second came, in contrast to the first, wins the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "b",
        )
        # The plural-noun hole, closed by Run 68: a plural role-noun
        # in the first slot ("employees", "steps") used to read as a
        # verb — its stem was no noun the gate knew — and landed on
        # B. The role-noun set now fails it closed, both directions,
        # with and without a parenthetical. The singular forms above
        # stay shared, as before.
        self.assertEqual(
            _fact_side(
                "And with the second employees, wins the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "shared",
        )
        self.assertEqual(
            _fact_side(
                "And with the second steps, in contrast to the first, wins the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "shared",
        )
        self.assertEqual(
            _fact_side(
                "And with the second outshines, in contrast to the first, comes home.",
                "Gemini 4",
                "Claude Opus",
            ),
            "shared",
        )
        self.assertEqual(
            _fact_side(
                "And with the second outshines, in contrast to the first, comes today.",
                "Gemini 4",
                "Claude Opus",
            ),
            "shared",
        )
        # A doubled parenthetical still fails closed past the one
        # skip (Run 63 pin, one clause further out).
        self.assertEqual(
            _fact_side(
                "And with the second outshines, unlike the first, unlike the second, comes the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "shared",
        )
        # Residuals, pinned: a time adverbial before the second
        # verb and a parenthetical after it are further positions;
        # the plain form has no fronted "with" to govern the
        # second clause, so it stays shared too.
        self.assertEqual(
            _fact_side(
                "And with the second outshines, yesterday comes the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "shared",
        )
        self.assertEqual(
            _fact_side(
                "And with the second outshines, in contrast to the first, comes, unlike the former, the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "shared",
        )
        self.assertEqual(
            _fact_side(
                "The second outshines, comes the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "shared",
        )
        self.assertEqual(
            _fact_side(
                "The latter outshines, comes the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "shared",
        )
        # Deliberate behaviour changes, pinned (not regressions):
        # a fact with a second clause AND a clause about the other
        # side now reads both its subjects, the Run 53 way — two
        # claims about two sides is shared-"both".
        for fact in (
            "And with the latter outshines, comes the prize, and the former wins.",
            "The former wins, and with the latter outshines, comes the prize.",
            "And with the second outshines, in contrast to the first, comes the prize, and the former wins.",
        ):
            self.assertEqual(
                _fact_side_detail(fact, "Gemini 4", "Claude Opus"),
                ("shared", "both"),
                fact,
            )
        # The repeated-pointer edge, fixed in Run 69: the same
        # pointer word twice, first as the parenthetical object and
        # then as a subject ("... in contrast to the former, comes
        # the prize, and the former wins.") — ``_pointer_sides``
        # now consults every occurrence, so the later subject is
        # seen and the fact lands shared-"both", the way the
        # two-subject facts above already did. Before Run 69 both
        # landed on B (probe-measured, /tmp/probe_run69_repeat.py).
        self.assertEqual(
            _fact_side_detail(
                "And with the latter outshines, in contrast to the former, comes the prize, and the former wins.",
                "Gemini 4",
                "Claude Opus",
            ),
            ("shared", "both"),
        )
        self.assertEqual(
            _fact_side_detail(
                "And with the second outshines, in contrast to the first, comes the prize, and the first wins.",
                "Gemini 4",
                "Claude Opus",
            ),
            ("shared", "both"),
        )
        # Old-guard pins: a noun in the first verb slot, the Run 52
        # parenthetical, and a genuine mid-clause object.
        self.assertEqual(
            _fact_side(
                "And with the latter CEO wins the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "shared",
        )
        self.assertEqual(
            _fact_side(
                "It is cheap, and with the latter close behind.",
                "Gemini 4",
                "Claude Opus",
            ),
            "shared",
        )
        self.assertEqual(
            _fact_side(
                "The former contrasts with the latter wins the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "a",
        )

    def test_fact_side_plain_time_adverbial(self):
        # Run 66: the same skip in the plain form — "The latter
        # yesterday wins the prize." stayed shared (only "last week"
        # ever worked, by accident). The skip runs right before the
        # follower checks, so a time phrase, a parenthetical after
        # it, and adverbs after it all read through.
        def kind(fact, word):
            m = re.search(r"\bthe\s+" + word + r"\b", fact.lower())
            self.assertIsNotNone(m, fact)
            return _pointer_use_kind(fact.lower(), m)

        _two_word = (
            "last week", "next week", "this week", "last month",
            "next month", "last year", "this morning", "next evening",
            "last night", "this afternoon", "last Monday",
            "next Friday", "last time", "next time", "this time",
            "last weekend", "next weekend", "this weekend",
            "next day", "last day", "this day", "last fall",
            "next spring", "last summer", "next winter", "this spring",
        )
        for phrase in _two_word:
            self.assertEqual(
                _fact_side(
                    f"The latter {phrase} wins the prize.",
                    "Gemini 4",
                    "Claude Opus",
                ),
                "b",
                phrase,
            )
            self.assertEqual(
                _fact_side(
                    f"The former {phrase} wins the prize.",
                    "Gemini 4",
                    "Claude Opus",
                ),
                "a",
                phrase,
            )
        _single_word = (
            "yesterday", "today", "tomorrow", "tonight", "soon",
            "late", "now", "then",
        )
        for word in _single_word:
            self.assertEqual(
                _fact_side(
                    f"The latter {word} wins the prize.",
                    "Gemini 4",
                    "Claude Opus",
                ),
                "b",
                word,
            )
            self.assertEqual(
                _fact_side(
                    f"The former {word} wins the prize.",
                    "Gemini 4",
                    "Claude Opus",
                ),
                "a",
                word,
            )
        # Ordinals: "wins" lands (it is a marker itself); "runs"
        # stays shared by design — no comparative vocabulary at
        # all, the Run 38 gate, the same as the no-time twin.
        self.assertEqual(
            _fact_side(
                "The second yesterday wins the prize.", "Gemini 4", "Claude Opus"
            ),
            "b",
        )
        self.assertEqual(
            _fact_side(
                "The second yesterday runs the prize.", "Gemini 4", "Claude Opus"
            ),
            "shared",
        )
        # Adverb mixes, parenthetical on either side, and the
        # contrast phrases after a time phrase.
        self.assertEqual(
            _fact_side(
                "The latter yesterday clearly wins the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "b",
        )
        self.assertEqual(
            _fact_side(
                "The latter clearly yesterday wins the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "b",
        )
        self.assertEqual(
            _fact_side(
                "The latter yesterday, unlike the former, wins.",
                "Gemini 4",
                "Claude Opus",
            ),
            "b",
        )
        self.assertEqual(
            _fact_side(
                "The latter, unlike the former, yesterday wins.",
                "Gemini 4",
                "Claude Opus",
            ),
            "b",
        )
        self.assertEqual(
            _fact_side(
                "The former yesterday in contrast to the latter wins.",
                "Gemini 4",
                "Claude Opus",
            ),
            "a",
        )
        self.assertEqual(
            _fact_side(
                "The former yesterday compared with the latter wins.",
                "Gemini 4",
                "Claude Opus",
            ),
            "a",
        )
        self.assertEqual(
            _fact_side(
                "The former yesterday instead of the latter wins.",
                "Gemini 4",
                "Claude Opus",
            ),
            "a",
        )
        # A doubled parenthetical in the plain form reads the way
        # its no-time twin already did (the two skips above each
        # consume one — pre-existing, pinned, not introduced here).
        self.assertEqual(
            _fact_side(
                "The latter yesterday, unlike the former, unlike the latter, wins.",
                "Gemini 4",
                "Claude Opus",
            ),
            "b",
        )
        self.assertEqual(
            _fact_side(
                "The latter, unlike the former, unlike the latter, wins.",
                "Gemini 4",
                "Claude Opus",
            ),
            "b",
        )
        # Twins: a noun after the phrase reads the way its no-time
        # twin does ("model" is a listed noun, "step" and "meeting"
        # are none of the things the gate knows, "report" is a
        # listed verb — the adverb precedent reads the same way).
        self.assertEqual(
            kind("The former yesterday model wins.", "former"), "noun"
        )
        self.assertEqual(
            _fact_side(
                "The former yesterday model wins.", "Gemini 4", "Claude Opus"
            ),
            "a",
        )
        self.assertEqual(
            kind("The former yesterday step wins.", "former"), ""
        )
        self.assertEqual(
            _fact_side(
                "The former yesterday step wins.", "Gemini 4", "Claude Opus"
            ),
            "shared",
        )
        self.assertEqual(
            kind("The former next week report was wrong.", "former"), "verb"
        )
        self.assertEqual(
            _fact_side(
                "The former next week report was wrong.",
                "Gemini 4",
                "Claude Opus",
            ),
            "a",
        )
        self.assertEqual(
            kind("The latter this morning meeting was cancelled.", "latter"), ""
        )
        self.assertEqual(
            _fact_side(
                "The latter this morning meeting was cancelled.",
                "Gemini 4",
                "Claude Opus",
            ),
            "shared",
        )
        self.assertEqual(
            kind("The former today CEO praised the tool.", "former"), ""
        )
        self.assertEqual(
            _fact_side(
                "The former today CEO praised the tool.",
                "Gemini 4",
                "Claude Opus",
            ),
            "shared",
        )
        # Guards: a bare verb, a determiner after the phrase, and
        # the direct object all behave the way they did without
        # the phrase.
        self.assertEqual(
            _fact_side(
                "The latter yesterday wins.", "Gemini 4", "Claude Opus"
            ),
            "b",
        )
        self.assertEqual(
            _fact_side(
                "The latter yesterday the prize wins.",
                "Gemini 4",
                "Claude Opus",
            ),
            "shared",
        )
        self.assertEqual(
            _fact_side(
                "The former beats the latter last week wins the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "a",
        )
        self.assertEqual(
            _fact_side(
                "The former yesterday beats the latter.",
                "Gemini 4",
                "Claude Opus",
            ),
            "a",
        )
        # Stacked phrases in the plain form too.
        self.assertEqual(
            _fact_side(
                "The latter last Monday morning wins the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "b",
        )

    def test_compare_items_fronted_with_time_adverbial_pointer_facts(self):
        # Run 66, end to end: a time-adverbial fact in a fronted
        # "with" phrase lands on its side through level 2, no
        # embedder needed. Before Run 66 both facts stayed shared
        # (probe-measured).
        facts = {
            "facts": [
                {"fact": "Gemini 4 is fast and cheap.", "source": "Gemini 4 speed"},
                {"fact": "Claude Opus writes careful code.", "source": "Claude Opus coding"},
                {"fact": "And with the second last week wins the prize.", "source": "AI news roundup"},
                {"fact": "And with the first yesterday comes victory.", "source": "AI news roundup"},
                {"fact": "It does something.", "source": "AI news roundup"},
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
        self.assertEqual((out["sideACount"], out["sideBCount"], out["sharedCount"]), (2, 2, 1))
        self.assertEqual(out["sideAFacts"][1]["fact"], "And with the first yesterday comes victory.")
        self.assertEqual(out["sideBFacts"][1]["fact"], "And with the second last week wins the prize.")
        self.assertEqual(out["sharedFacts"][0]["fact"], "It does something.")
        self.assertEqual(out["confidence"], 0.7)

    def test_compare_items_fronted_with_second_clause_pointer_facts(self):
        # Run 67, end to end: a second-clause fact in a fronted
        # "with" phrase lands on its side through level 2, no
        # embedder needed. Before Run 67 both facts stayed shared
        # (probe-measured).
        facts = {
            "facts": [
                {"fact": "Gemini 4 is fast and cheap.", "source": "Gemini 4 speed"},
                {"fact": "Claude Opus writes careful code.", "source": "Claude Opus coding"},
                {"fact": "And with the second outshines, in contrast to the first, comes the prize.", "source": "AI news roundup"},
                {"fact": "And with the first wins, unlike the latter, comes victory.", "source": "AI news roundup"},
                {"fact": "It does something.", "source": "AI news roundup"},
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
        self.assertEqual((out["sideACount"], out["sideBCount"], out["sharedCount"]), (2, 2, 1))
        self.assertEqual(out["sideAFacts"][1]["fact"], "And with the first wins, unlike the latter, comes victory.")
        self.assertEqual(out["sideBFacts"][1]["fact"], "And with the second outshines, in contrast to the first, comes the prize.")
        self.assertEqual(out["sharedFacts"][0]["fact"], "It does something.")
        self.assertEqual(out["confidence"], 0.7)

    def test_fact_side_fronted_with_second_clause_role_nouns(self):
        # Run 68: a plural role-noun in the first slot of the
        # second-clause read fails closed instead of reading as a
        # verb. Sweep the whole set — every plural stays shared in
        # the same shape the Run 67 pins landed on B in.
        for base in sorted(_FRONTED_ROLE_NOUNS):
            plural = base + "es" if base.endswith("s") else base + "s"
            with self.subTest(base=base, plural=plural):
                self.assertEqual(
                    _fact_side(
                        f"And with the second {plural}, wins the prize.",
                        "Gemini 4",
                        "Claude Opus",
                    ),
                    "shared",
                )
        # The same close, both directions, with a parenthetical,
        # without one, and with a bare-noun object after the second
        # verb — the gate is the only thing that changed, so the
        # shape around it does not matter.
        self.assertEqual(
            _fact_side(
                "And with the first employees, wins the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "shared",
        )
        self.assertEqual(
            _fact_side(
                "And with the second employees wins the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "shared",
        )
        self.assertEqual(
            _fact_side(
                "And with the second employees, wins victory.",
                "Gemini 4",
                "Claude Opus",
            ),
            "shared",
        )
        self.assertEqual(
            _fact_side_detail(
                "And with the second employees, wins the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            ("shared", "unattributed"),
        )
        # The helper itself: plurals read, "-ed"/"-ing" forms and
        # real verbs do not, a bare singular does not.
        self.assertTrue(_is_plural_role_noun("employees"))
        self.assertTrue(_is_plural_role_noun("steps"))
        self.assertTrue(_is_plural_role_noun("bosses"))
        self.assertTrue(_is_plural_role_noun("colleagues"))
        self.assertTrue(_is_plural_role_noun("teams"))
        self.assertTrue(_is_plural_role_noun("staffs"))
        self.assertFalse(_is_plural_role_noun("stepped"))
        self.assertFalse(_is_plural_role_noun("outshines"))
        self.assertFalse(_is_plural_role_noun("builds"))
        self.assertFalse(_is_plural_role_noun("step"))
        self.assertFalse(_is_plural_role_noun("employeesx"))
        # The set is curated disjoint: no member's stems hit a
        # listed verb, and no member is already a known noun — so
        # the gate change cannot close a real verb reading, and the
        # set never duplicates ``_POINTER_NOUNS``.
        for base in _FRONTED_ROLE_NOUNS:
            self.assertFalse(
                _word_stems(base) & _POINTER_VERBS,
                base,
            )
        self.assertFalse(_FRONTED_ROLE_NOUNS & _POINTER_NOUNS)
        # Verb precedence: a listed verb still wins the gate even
        # when its stem is also a noun ("build"/"release" are in
        # both sets), so those plurals still land.
        self.assertEqual(
            _fact_side(
                "And with the second builds, wins the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "b",
        )
        self.assertEqual(
            _fact_side(
                "And with the second releases, wins the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "b",
        )
        # Plural-only scope: the "-ed" forms of the same roots are
        # verb forms with no noun reading, so they still land as
        # verbs — only the plural is closed.
        self.assertEqual(
            _fact_side(
                "And with the second stepped, wins the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "b",
        )
        self.assertEqual(
            _fact_side(
                "And with the second staged, wins the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "b",
        )
        self.assertEqual(
            _fact_side(
                "And with the second tasked, wins the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "b",
        )
        # The helper itself, direct: a role-noun plural fails the
        # second-clause read, a real verb and a listed verb pass it.
        self.assertFalse(
            _is_fronted_accompaniment(["employees", "wins", "the", "prize"])
        )
        self.assertFalse(
            _is_fronted_accompaniment(["steps", "wins", "the", "prize"])
        )
        self.assertTrue(
            _is_fronted_accompaniment(["outshines", "comes", "the", "prize"])
        )
        self.assertTrue(
            _is_fronted_accompaniment(["builds", "wins", "the", "prize"])
        )
        # Deliberate non-change: the single-clause trade-off is
        # untouched — a role-noun plural with an article object
        # directly after it still reads as a verb, the way "CEO
        # the prize" does.
        self.assertEqual(
            _fact_side(
                "And with the second employees the prize.",
                "Gemini 4",
                "Claude Opus",
            ),
            "b",
        )

    def test_compare_items_fronted_with_second_clause_role_noun_facts(self):
        # Run 68, end to end: a role-noun-plural second-clause fact
        # stays shared through level 2, no embedder needed. Before
        # Run 68 both facts landed on their side (probe-measured).
        facts = {
            "facts": [
                {"fact": "Gemini 4 is fast and cheap.", "source": "Gemini 4 speed"},
                {"fact": "Claude Opus writes careful code.", "source": "Claude Opus coding"},
                {"fact": "And with the second employees, wins the prize.", "source": "AI news roundup"},
                {"fact": "And with the first steps, comes victory.", "source": "AI news roundup"},
                {"fact": "It does something.", "source": "AI news roundup"},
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
        self.assertEqual((out["sideACount"], out["sideBCount"], out["sharedCount"]), (1, 1, 3))
        self.assertEqual(
            [f["fact"] for f in out["sharedFacts"]],
            [
                "And with the second employees, wins the prize.",
                "And with the first steps, comes victory.",
                "It does something.",
            ],
        )

    def test_fact_side_repeated_pointer(self):
        # Run 69: ``_pointer_sides`` consults every occurrence of a
        # pointer word, not just the first. A word repeated in a
        # later clause — first as an object, then as a subject —
        # now contributes both roles, so the fact lands
        # shared-"both" instead of on the first verb's side. The
        # single-clause twins do the same; the mirrored directions
        # do too; and a plain "than" object followed by a subject
        # clause is no different from the fronted-"with" shape.
        for fact in (
            "And with the latter outshines, in contrast to the former, comes the prize, and the former wins.",
            "And with the second outshines, in contrast to the first, comes the prize, and the first wins.",
            "And with the latter comes the prize, in contrast to the former, and the former wins.",
            "And with the second comes the prize, in contrast to the first, and the first wins.",
            "And with the former outshines, in contrast to the latter, comes the prize, and the latter wins.",
            "And with the first outshines, in contrast to the second, comes the prize, and the second wins.",
            "And with the former comes the prize, in contrast to the latter, and the latter wins.",
            "The former is faster than the latter, and the latter wins.",
            "The latter is faster than the former, and the former wins.",
            "The former is faster than the latter, and the latter is cheaper.",
            "The former is faster than the latter, and the latter wins, and the latter is cheaper.",
            "The first wins, and the second is faster than the first, and the first is cheaper.",
        ):
            self.assertEqual(
                _fact_side_detail(fact, "Gemini 4", "Claude Opus"),
                ("shared", "both"),
                fact,
            )
        # A first occurrence that is no pointer at all no longer
        # hides a later real subject: "The former CEO ..." is a
        # role, "and the former wins." is a subject — the fact is
        # about the former. Same for a sequence step, where the
        # later "wins" is the marker that lets the ordinal count
        # (Run 38); "runs" is no marker, so that twin stays shared
        # by design, pinned.
        self.assertEqual(
            _fact_side_detail(
                "The former CEO praised the tool, and the former wins.",
                "Gemini 4",
                "Claude Opus",
            ),
            ("a", "pronoun"),
        )
        self.assertEqual(
            _fact_side_detail(
                "The first step is to install it, and the first wins.",
                "Gemini 4",
                "Claude Opus",
            ),
            ("a", "pronoun"),
        )
        self.assertEqual(
            _fact_side_detail(
                "The first step is to install it, and the first runs.",
                "Gemini 4",
                "Claude Opus",
            ),
            ("shared", "unattributed"),
        )
        # Object-then-subject without a fronted "with": the object
        # pointer alone attributes nothing, the subject does.
        self.assertEqual(
            _fact_side_detail(
                "It is cheap, unlike the latter, and the former wins.",
                "Gemini 4",
                "Claude Opus",
            ),
            ("a", "pronoun"),
        )
        self.assertEqual(
            _fact_side_detail(
                "It is cheap, unlike the former, and the latter wins.",
                "Gemini 4",
                "Claude Opus",
            ),
            ("b", "pronoun"),
        )
        # A later occurrence that is a noun-follower subject, and
        # an object pointer that gives way to a real subject about
        # the same side (the exclusion is for object-only facts).
        self.assertEqual(
            _fact_side_detail(
                "It is cheap, unlike the latter, and the latter model wins.",
                "Gemini 4",
                "Claude Opus",
            ),
            ("b", "pronoun"),
        )
        self.assertEqual(
            _fact_side_detail(
                "It is cheap, unlike the latter. The latter is expensive.",
                "Gemini 4",
                "Claude Opus",
            ),
            ("b", "pronoun"),
        )
        # Same-role repeats and subject-plus-object of one side are
        # unchanged — the sets collapse them, so no new "both".
        self.assertEqual(
            _fact_side_detail(
                "The former wins, and the former is faster.",
                "Gemini 4",
                "Claude Opus",
            ),
            ("a", "pronoun"),
        )
        self.assertEqual(
            _fact_side_detail(
                "The latter wins, and the latter is faster.",
                "Gemini 4",
                "Claude Opus",
            ),
            ("b", "pronoun"),
        )
        self.assertEqual(
            _fact_side_detail(
                "The former wins the prize, unlike the former.",
                "Gemini 4",
                "Claude Opus",
            ),
            ("a", "pronoun"),
        )
        # A later occurrence that is a role again, or a possessive,
        # contributes nothing — the verdict stays with the real
        # subject.
        self.assertEqual(
            _fact_side_detail(
                "The former wins, and the former CEO resigned.",
                "Gemini 4",
                "Claude Opus",
            ),
            ("a", "pronoun"),
        )
        self.assertEqual(
            _fact_side_detail(
                "The latter wins, and the former, the latter's rival, loses.",
                "Gemini 4",
                "Claude Opus",
            ),
            ("b", "pronoun"),
        )
        # Two object pointers of different sides plus one subject:
        # the subject's side, as before.
        self.assertEqual(
            _fact_side_detail(
                "It is cheap, unlike the latter, unlike the former, and the former wins.",
                "Gemini 4",
                "Claude Opus",
            ),
            ("a", "pronoun"),
        )
        # Object-only repeats are still unattributed at level 2.
        self.assertEqual(
            _fact_side_detail(
                "It is cheap, unlike the latter, and unlike the former.",
                "Gemini 4",
                "Claude Opus",
            ),
            ("shared", "unattributed"),
        )

    def test_pointer_sides_every_occurrence(self):
        # Run 69, direct: the helper itself consults every match.
        a, b = "Gemini 4", "Claude Opus"
        self.assertEqual(
            _pointer_sides(
                "and with the latter outshines, in contrast to the former, comes the prize, and the former wins.",
                a,
                b,
            ),
            ({"a", "b"}, {"a"}),
        )
        # A role first, a subject second: only the subject counts.
        self.assertEqual(
            _pointer_sides(
                "the former ceo praised the tool, and the former wins.",
                a,
                b,
            ),
            ({"a"}, set()),
        )
        # Same pointer as subject and object: both sets carry it.
        self.assertEqual(
            _pointer_sides("the former wins the prize, unlike the former.", a, b),
            ({"a"}, {"a"}),
        )
        # Object-only repeats: both sides in the object set.
        self.assertEqual(
            _pointer_sides(
                "it is cheap, unlike the latter, and unlike the former.",
                a,
                b,
            ),
            (set(), {"a", "b"}),
        )
        # No pointer at all: both empty, as before.
        self.assertEqual(
            _pointer_sides("it is fast and cheap.", a, b), (set(), set())
        )

    def test_object_pointer_side_repeated_pointer(self):
        # Run 69: the exclusion follows the same every-occurrence
        # reading — an object pointer that a later real subject
        # about the same side accompanies is no exclusion (level 2
        # already attributes the fact), while a lone object pointer
        # still excludes exactly as before.
        a, b = "Gemini 4", "Claude Opus"
        self.assertEqual(
            _object_pointer_side("It is cheap, unlike the latter.", a, b), "b"
        )
        self.assertEqual(
            _object_pointer_side(
                "It is cheap, unlike the latter. The latter is expensive.", a, b
            ),
            "",
        )
        self.assertEqual(
            _object_pointer_side(
                "It is cheap, unlike the latter, and the former wins.", a, b
            ),
            "",
        )
        self.assertEqual(
            _object_pointer_side(
                "It is cheap, unlike the latter, and unlike the former.", a, b
            ),
            "",
        )

    def test_compare_items_repeated_pointer_facts(self):
        # Run 69, end to end: a repeated-pointer fact lands in
        # sharedFacts through level 2, no embedder needed. Before
        # Run 69 both repeated-pointer facts landed on one side
        # (probe-measured).
        facts = {
            "facts": [
                {"fact": "Gemini 4 is fast and cheap.", "source": "Gemini 4 speed"},
                {"fact": "Claude Opus writes careful code.", "source": "Claude Opus coding"},
                {"fact": "And with the latter outshines, in contrast to the former, comes the prize, and the former wins.", "source": "AI news roundup"},
                {"fact": "The former is faster than the latter, and the latter wins.", "source": "AI news roundup"},
                {"fact": "It does something.", "source": "AI news roundup"},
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
        self.assertEqual((out["sideACount"], out["sideBCount"], out["sharedCount"]), (1, 1, 3))
        self.assertEqual(
            [f["fact"] for f in out["sharedFacts"]],
            [
                "And with the latter outshines, in contrast to the former, comes the prize, and the former wins.",
                "The former is faster than the latter, and the latter wins.",
                "It does something.",
            ],
        )

    def test_compare_items_fronted_with_multi_word_parenthetical_pointer_facts(self):
        # Run 64, end to end: an ordinal in a fronted "with" phrase
        # whose parenthetical contrast is a multi-word phrase lands
        # on its side through level 2, no embedder needed. Before
        # Run 64 both facts stayed shared (probe-measured).
        facts = {
            "facts": [
                {"fact": "Gemini 4 is fast and cheap.", "source": "Gemini 4 speed"},
                {"fact": "Claude Opus writes careful code.", "source": "Claude Opus coding"},
                {"fact": "And with the second outshines, in contrast to the former, the prize.", "source": "AI news roundup"},
                {"fact": "And with the first, compared with the latter, comes victory.", "source": "AI news roundup"},
                {"fact": "It does something.", "source": "AI news roundup"},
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
        self.assertEqual((out["sideACount"], out["sideBCount"], out["sharedCount"]), (2, 2, 1))
        self.assertEqual(out["sideAFacts"][1]["fact"], "And with the first, compared with the latter, comes victory.")
        self.assertEqual(out["sideBFacts"][1]["fact"], "And with the second outshines, in contrast to the former, the prize.")
        self.assertEqual(out["sharedFacts"][0]["fact"], "It does something.")
        self.assertEqual(out["confidence"], 0.7)

    def test_compare_items_shape_rule_verb_slot_pointer_facts(self):
        # Run 57, end to end: a two-clause fact whose second clause
        # re-states the first subject lands on that subject through
        # level 2, no embedder needed. Before Run 57 both facts
        # landed shared-"both" (probe-measured).
        facts = {
            "facts": [
                {"fact": "Gemini 4 is fast and cheap.", "source": "Gemini 4 speed"},
                {"fact": "Claude Opus writes careful code.", "source": "Claude Opus coding"},
                {
                    "fact": "The former beats the latter, and with the former comes the prize.",
                    "source": "AI news roundup",
                },
                {
                    "fact": "The latter beats the former, and with the latter comes the prize.",
                    "source": "AI news roundup",
                },
                {"fact": "It does something.", "source": "AI news roundup"},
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
        self.assertEqual((out["sideACount"], out["sideBCount"], out["sharedCount"]), (2, 2, 1))
        self.assertEqual(
            out["sideAFacts"][1]["fact"],
            "The former beats the latter, and with the former comes the prize.",
        )
        self.assertEqual(
            out["sideBFacts"][1]["fact"],
            "The latter beats the former, and with the latter comes the prize.",
        )
        self.assertEqual(out["sharedFacts"][0]["fact"], "It does something.")
        self.assertEqual(out["confidence"], 0.7)

    def test_compare_items_direct_object_backward_rule_pointer_facts(self):
        # Run 58, end to end: a dangling-verb fact whose pointer is
        # already the direct object lands on the subject's side
        # through level 2, no embedder needed. Before Run 58 both
        # facts landed shared-"both" (probe-measured).
        facts = {
            "facts": [
                {"fact": "Gemini 4 is fast and cheap.", "source": "Gemini 4 speed"},
                {"fact": "Claude Opus writes careful code.", "source": "Claude Opus coding"},
                {
                    "fact": "The former beats the latter wins the prize.",
                    "source": "AI news roundup",
                },
                {
                    "fact": "The latter beats the former wins the prize.",
                    "source": "AI news roundup",
                },
                {"fact": "It does something.", "source": "AI news roundup"},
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
        self.assertEqual((out["sideACount"], out["sideBCount"], out["sharedCount"]), (2, 2, 1))
        self.assertEqual(
            out["sideAFacts"][1]["fact"],
            "The former beats the latter wins the prize.",
        )
        self.assertEqual(
            out["sideBFacts"][1]["fact"],
            "The latter beats the former wins the prize.",
        )
        self.assertEqual(out["sharedFacts"][0]["fact"], "It does something.")
        self.assertEqual(out["confidence"], 0.7)

    def test_compare_items_no_comma_discourse_pointer_facts(self):
        # Run 59, end to end: a no-comma discourse adverbial fact
        # lands on its pointer's side through level 2, no embedder
        # needed. Before Run 59 both facts landed shared
        # (probe-measured, /tmp/probe_run59_discourse.py).
        facts = {
            "facts": [
                {"fact": "Gemini 4 is fast and cheap.", "source": "Gemini 4 speed"},
                {"fact": "Claude Opus writes careful code.", "source": "Claude Opus coding"},
                {
                    "fact": "Instead the former wins.",
                    "source": "AI news roundup",
                },
                {
                    "fact": "Therefore the latter wins.",
                    "source": "AI news roundup",
                },
                {"fact": "It does something.", "source": "AI news roundup"},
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
        self.assertEqual((out["sideACount"], out["sideBCount"], out["sharedCount"]), (2, 2, 1))
        self.assertEqual(
            out["sideAFacts"][1]["fact"],
            "Instead the former wins.",
        )
        self.assertEqual(
            out["sideBFacts"][1]["fact"],
            "Therefore the latter wins.",
        )
        self.assertEqual(out["sharedFacts"][0]["fact"], "It does something.")
        self.assertEqual(out["confidence"], 0.7)

    def test_compare_items_multi_word_discourse_pointer_facts(self):
        # Run 60, end to end: a multi-word discourse marker fact
        # lands on its pointer's side through level 2, no embedder
        # needed. Before Run 60 both facts landed shared
        # (probe-measured, /tmp/probe_run60_markers.py).
        facts = {
            "facts": [
                {"fact": "Gemini 4 is fast and cheap.", "source": "Gemini 4 speed"},
                {"fact": "Claude Opus writes careful code.", "source": "Claude Opus coding"},
                {
                    "fact": "In fact the former wins.",
                    "source": "AI news roundup",
                },
                {
                    "fact": "On the other hand the latter wins.",
                    "source": "AI news roundup",
                },
                {"fact": "It does something.", "source": "AI news roundup"},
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
        self.assertEqual((out["sideACount"], out["sideBCount"], out["sharedCount"]), (2, 2, 1))
        self.assertEqual(
            out["sideAFacts"][1]["fact"],
            "In fact the former wins.",
        )
        self.assertEqual(
            out["sideBFacts"][1]["fact"],
            "On the other hand the latter wins.",
        )
        self.assertEqual(out["sharedFacts"][0]["fact"], "It does something.")
        self.assertEqual(out["confidence"], 0.7)

    def test_compare_items_object_pointer_facts(self):
        facts = {
            "facts": [
                {"fact": "Gemini 4 is fast and cheap.", "source": "Gemini 4 speed"},
                {"fact": "Gemini 4 answers in milliseconds.", "source": "Gemini 4 speed"},
                {"fact": "Claude Opus writes careful code.", "source": "Claude Opus coding"},
                {"fact": "Claude Opus reviews its own output.", "source": "Claude Opus coding"},
                {"fact": "It is cheap, unlike the latter.", "source": "AI benchmark notes"},
                {"fact": "It writes careful code, unlike the former.", "source": "AI benchmark notes"},
                {"fact": "It is cheap, unlike the former.", "source": "AI benchmark notes"},
                {"fact": "It does something.", "source": "AI benchmark notes"},
            ],
            "factCount": 8,
        }

        def run(registry):
            return registry.default_handler(
                "compare_items",
                _threaded_input(
                    "Compare Gemini 4 with Claude Opus — sort the gathered facts by side",
                    {"extract_facts": facts},
                ),
            )

        # Fake API embeddings: the ambiguous "unlike the former" fact
        # lands on B only through the exclusion; without it the "cheap"
        # content would put it on A.
        api_registry = _make_registry(
            self.tmp.name, search_fn=_canned_search(_CANNED_COMPARE), embed_fn=_fake_embed
        )
        out = run(api_registry)
        self.assertEqual((out["sideACount"], out["sideBCount"], out["sharedCount"]), (3, 4, 1))
        self.assertEqual(out["sideAFacts"][2]["fact"], "It is cheap, unlike the latter.")
        self.assertEqual(
            out["sideBFacts"][2]["fact"], "It writes careful code, unlike the former."
        )
        self.assertEqual(out["sideBFacts"][3]["fact"], "It is cheap, unlike the former.")
        self.assertEqual(out["sharedFacts"][0]["fact"], "It does something.")
        # Local path: the first two object-pointer facts still land
        # (their content shares words with the right side), but the
        # ambiguous twin stays shared — its runner-up has no shared
        # word with side B, so the exclusion cannot rescue it there.
        out_local = run(self.registry)
        self.assertEqual(
            (out_local["sideACount"], out_local["sideBCount"], out_local["sharedCount"]),
            (3, 3, 2),
        )
        self.assertEqual(out_local["sideAFacts"][2]["fact"], "It is cheap, unlike the latter.")
        self.assertEqual(
            out_local["sideBFacts"][2]["fact"], "It writes careful code, unlike the former."
        )
        self.assertEqual(out_local["sharedFacts"][0]["fact"], "It is cheap, unlike the former.")
        self.assertEqual(out_local["sharedFacts"][1]["fact"], "It does something.")

    def test_compare_goal_object_pointer_end_to_end(self):
        api_registry = _make_registry(
            self.tmp.name,
            search_fn=_canned_search(_CANNED_COMPARE_OBJECT_POINTER),
            embed_fn=_fake_embed,
        )
        planner = _make_planner()
        report = planner.plan_goal(
            "compare Gemini 4 with Claude Opus", default_handler=api_registry.default_handler
        )
        self.assertEqual(report["status"], "completed")
        compared = report["results"]["compare_items"]
        self.assertEqual(
            (compared["sideACount"], compared["sideBCount"], compared["sharedCount"]), (2, 3, 0)
        )
        summary = report["results"]["present_comparison"]["summary"]
        self.assertIn("It is cheap, unlike the latter.", summary)
        self.assertIn("It is cheap, unlike the former.", summary)
        self.assertIn("It writes careful code, unlike the former.", summary)

    def test_default_embed_fn_uses_settings_key(self):
        import src.intelligence.step_handlers as sh

        calls = []

        def recording_embed(text, key):
            calls.append((text, key))
            return _fake_embed(text)

        real = sh.compute_gemini_embedding
        settings = types.SimpleNamespace(api_key="fake-key")
        registry = _make_registry(
            self.tmp.name,
            search_fn=_canned_search(_CANNED_COMPARE_API),
            settings_getter=lambda: settings,
        )
        try:
            sh.compute_gemini_embedding = recording_embed
            out = self._run_compare(registry)
        finally:
            sh.compute_gemini_embedding = real
        self.assertTrue(calls, "the default embedder should call the API")
        self.assertTrue(all(key == "fake-key" for _, key in calls))
        self.assertEqual((out["sideACount"], out["sideBCount"], out["sharedCount"]), (2, 2, 1))
        # No key: the API is never called and the local path runs instead.
        calls.clear()
        settings.api_key = ""
        try:
            sh.compute_gemini_embedding = recording_embed
            out = self._run_compare(registry)
        finally:
            sh.compute_gemini_embedding = real
        self.assertEqual(calls, [])
        self.assertEqual((out["sideACount"], out["sideBCount"], out["sharedCount"]), (1, 1, 3))

    def test_resolve_embed_fn_without_settings(self):
        # No override and no settings getter: no embedder at all.
        self.assertIsNone(self.registry._resolve_embed_fn())

        def raising():
            raise RuntimeError("settings unavailable")

        registry = _make_registry(
            self.tmp.name, search_fn=_canned_search(_CANNED_COMPARE_API), settings_getter=raising
        )
        # A getter that raises never breaks the plan — the embedder
        # returns None per text and the local path runs instead.
        out = self._run_compare(registry)
        self.assertEqual((out["sideACount"], out["sideBCount"], out["sharedCount"]), (1, 1, 3))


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
            from src.intelligence.engine import UserIntelligenceEngine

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
        from src.intelligence.engine import UserIntelligenceEngine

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
