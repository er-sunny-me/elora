"""Approval gate for organise file moves (Run 27, roadmap #3/#4 — Run 26
limitation (8): organise goals were dry-run only; file moves had no
approval path at all).

Covered here, all offline (temp workspace, stub search):

- Registry `apply_planned_moves`: applies a planned move list, creates
  category dirs, skips a missing source without killing the batch, never
  overwrites an existing destination, refuses paths that escape the
  workspace root, and rejects a malformed call.
- Engine wiring: `apply_organise_moves` delegates to the registry.
- Backend methods on a bare backend instance (same harness as Run 26):
  an organise plan finishes `awaiting_approval` with the move list and
  nothing moved; approve moves the files, marks the plan `applied` and
  writes an `approved` audit line; decline moves nothing and writes a
  `declined` line; a colliding destination gives `partially_applied`
  with the collision skipped and the existing file untouched; unknown
  ids, non-bool `approved`, deciding a non-organise plan, and deciding
  twice are all rejected; `full_access` auto-applies (audited
  `auto_allowed`) instead of waiting.
- Run 28: `list_goal_plans` — the dashboard panel's source: empty list,
  newest-first summaries with the report stripped, and a decide
  reflected in the next list read.
- Run 29: `resultSummary` — finished research/summarise/write/download/
  compare plans carry a compact result summary (text + detail) in the
  record and the list; organise and failed plans carry none.
- Run 30: `get_goal_plan` — the full-report viewer's source: the
  single-plan GET carries the whole planner report, while the list
  strips it.
- Run 31: live step progress — the record carries a compact `progress`
  (total / current step / per-step status) that the list keeps, and
  every step transition is broadcast as `goal_plan_progress`.
"""
import json
import os
import sys
import tempfile
import threading
import time
import types
import unittest

from src.core.approval import ApprovalAudit
from src.intelligence.step_handlers import StepHandlerRegistry
from src.memory.memory_store import MemoryVectorStore


def setUpModule():
    # app.py pulls in audio_engine -> sounddevice, whose PortAudio lib is
    # missing on this box (same eviction pattern as test_pc_mic_wake.py).
    # The backend-method tests below never open an audio stream, so a bare
    # stub module is enough for the import to succeed.
    if "sounddevice" not in sys.modules:
        stub = types.ModuleType("sounddevice")
        stub.InputStream = type("InputStream", (), {})
        stub.OutputStream = type("OutputStream", (), {})
        sys.modules["sounddevice"] = stub
    global RosePcBackend
    from src.app import RosePcBackend as _Backend

    RosePcBackend = _Backend


def tearDownModule():
    # Evict app + audio_engine too: they bind to the stub at import time,
    # and later files (test_local_mic_input, test_local_speaker_playback)
    # install their own working fake sounddevice — a cached app bound to
    # this bare stub would leave their engine unable to start. Same
    # eviction pattern as test_local_mic_input.py.
    for name in ("src.app", "src.voice.audio_engine", "app", "audio_engine", "sounddevice"):
        sys.modules.pop(name, None)


def _canned_search(results):
    def search(topic):
        return {"ok": True, "provider": "stub", "query": topic, "results": list(results), "answer": None}

    return search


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


def _make_registry(tmp, **kw):
    return StepHandlerRegistry(store=None, workspace_root=tmp, search_fn=_canned_search(_CANNED_QC), **kw)


def _write(path, data=b"x"):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as fh:
        fh.write(data)


class TestApplyPlannedMoves(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = self.tmp.name
        self.inbox = os.path.join(self.root, "inbox")
        for name in ("report.pdf", "photo.png", "song.mp3"):
            _write(os.path.join(self.inbox, name), name.encode())

    def tearDown(self):
        self.tmp.cleanup()

    def _moves(self, names=("report.pdf", "photo.png", "song.mp3")):
        cats = {"report.pdf": "documents", "photo.png": "images", "song.mp3": "audio"}
        return [
            {"from": os.path.join(self.inbox, n), "to": os.path.join(self.inbox, cats[n], n), "category": cats[n]}
            for n in names
        ]

    def test_applies_moves_and_creates_category_dirs(self):
        registry = _make_registry(self.root)
        outcome = registry.apply_planned_moves(self._moves(), self.inbox)
        self.assertTrue(outcome["applied"])
        self.assertEqual(len(outcome["appliedMoves"]), 3)
        self.assertEqual(outcome["skippedMoves"], [])
        for name, cat in (("report.pdf", "documents"), ("photo.png", "images"), ("song.mp3", "audio")):
            self.assertTrue(os.path.isfile(os.path.join(self.inbox, cat, name)))
            self.assertFalse(os.path.exists(os.path.join(self.inbox, name)))

    def test_missing_source_is_skipped_not_fatal(self):
        registry = _make_registry(self.root)
        moves = self._moves() + [
            {"from": os.path.join(self.inbox, "gone.txt"), "to": os.path.join(self.inbox, "documents", "gone.txt"),
             "category": "documents"}
        ]
        outcome = registry.apply_planned_moves(moves, self.inbox)
        self.assertEqual(len(outcome["appliedMoves"]), 3)
        self.assertEqual(len(outcome["skippedMoves"]), 1)
        self.assertIn("missing", outcome["skippedMoves"][0]["reason"])

    def test_existing_destination_is_never_overwritten(self):
        registry = _make_registry(self.root)
        _write(os.path.join(self.inbox, "documents", "report.pdf"), b"keep-me")
        outcome = registry.apply_planned_moves(self._moves(), self.inbox)
        self.assertEqual(len(outcome["appliedMoves"]), 2)
        self.assertEqual(len(outcome["skippedMoves"]), 1)
        self.assertIn("already exists", outcome["skippedMoves"][0]["reason"])
        # The pre-existing file is untouched, the source still in place.
        with open(os.path.join(self.inbox, "documents", "report.pdf"), "rb") as fh:
            self.assertEqual(fh.read(), b"keep-me")
        self.assertTrue(os.path.isfile(os.path.join(self.inbox, "report.pdf")))

    def test_escape_paths_are_refused_move_by_move(self):
        registry = _make_registry(self.root)
        outside = os.path.join(tempfile.gettempdir(), "elora-escape-test.txt")
        _write(outside, b"nope")
        moves = self._moves() + [
            {"from": outside, "to": os.path.join(self.inbox, "documents", "elora-escape-test.txt"),
             "category": "documents"},
            {"from": os.path.join(self.inbox, "report.pdf"), "to": os.path.join(tempfile.gettempdir(), "stolen.pdf"),
             "category": "documents"},
        ]
        outcome = registry.apply_planned_moves(moves, self.inbox)
        self.assertEqual(len(outcome["appliedMoves"]), 3)
        self.assertEqual(len(outcome["skippedMoves"]), 2)
        self.assertTrue(all("workspace root" in s["reason"] for s in outcome["skippedMoves"]))
        self.assertFalse(os.path.exists(os.path.join(tempfile.gettempdir(), "stolen.pdf")))
        os.unlink(outside)

    def test_target_outside_root_raises(self):
        registry = _make_registry(self.root)
        with self.assertRaisesRegex(RuntimeError, "outside the workspace root"):
            registry.apply_planned_moves(self._moves(), "/etc")

    def test_malformed_moves_raise(self):
        registry = _make_registry(self.root)
        with self.assertRaisesRegex(RuntimeError, "must be a list"):
            registry.apply_planned_moves({"from": "x"}, self.inbox)

    def test_empty_move_list_is_a_noop(self):
        registry = _make_registry(self.root)
        outcome = registry.apply_planned_moves([], self.inbox)
        self.assertTrue(outcome["applied"])
        self.assertEqual(outcome["appliedMoves"], [])
        self.assertEqual(outcome["skippedMoves"], [])


class TestEngineApplyWiring(unittest.TestCase):
    def test_apply_organise_moves_delegates(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = MemoryVectorStore(db_path=os.path.join(tmp, "mem.db"))
            from src.intelligence.engine import UserIntelligenceEngine

            eng = UserIntelligenceEngine(store, start_worker=False, workspace_root=tmp)
            inbox = os.path.join(tmp, "inbox")
            _write(os.path.join(inbox, "a.txt"), b"a")
            outcome = eng.apply_organise_moves(
                [{"from": os.path.join(inbox, "a.txt"), "to": os.path.join(inbox, "documents", "a.txt"),
                  "category": "documents"}],
                inbox,
            )
            self.assertEqual(len(outcome["appliedMoves"]), 1)
            self.assertTrue(os.path.isfile(os.path.join(inbox, "documents", "a.txt")))
            eng.stop()


class _GoalPlanBackendHarness(unittest.TestCase):
    """Shared bare-backend harness for the goal-plan backend tests."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.inbox = os.path.join(self.tmp.name, "inbox")
        for name, data in {
            "report.pdf": b"%PDF-fake",
            "photo.png": b"\x89PNG-fake",
            "notes.txt": b"hello",
            "song.mp3": b"ID3-fake",
        }.items():
            _write(os.path.join(self.inbox, name), data)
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
        self.backend.settings = types.SimpleNamespace(approval_level="balanced")
        self.audit_path = os.path.join(self.tmp.name, "approval.jsonl")
        self.backend.controller = types.SimpleNamespace(audit=ApprovalAudit(path=self.audit_path))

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

    def _audit_lines(self):
        if not os.path.exists(self.audit_path):
            return []
        with open(self.audit_path, encoding="utf-8") as fh:
            return [json.loads(line) for line in fh if line.strip()]

    def _organise_plan(self):
        started = self.backend.start_goal_plan("organize inbox")
        self.assertTrue(started["ok"], started)
        return self._wait_for(started["planId"])

class TestBackendGoalPlanApproval(_GoalPlanBackendHarness):
    def test_organise_plan_waits_for_approval_and_moves_nothing(self):
        record = self._organise_plan()
        self.assertEqual(record["status"], "awaiting_approval")
        self.assertEqual(len(record["pendingMoves"]), 4)
        self.assertEqual(record["pendingTarget"], self.inbox)
        # Nothing moved yet — the dry run is still a dry run.
        self.assertEqual(sorted(os.listdir(self.inbox)), ["notes.txt", "photo.png", "report.pdf", "song.mp3"])
        self.assertEqual(self._audit_lines(), [])

    def test_approve_moves_files_and_audits(self):
        record = self._organise_plan()
        decided = self.backend.decide_goal_plan(record["id"], True)
        self.assertTrue(decided["ok"], decided)
        self.assertEqual(decided["status"], "applied")
        self.assertEqual(len(decided["appliedMoves"]), 4)
        self.assertEqual(decided["skippedMoves"], [])
        self.assertTrue(os.path.isfile(os.path.join(self.inbox, "documents", "report.pdf")))
        self.assertTrue(os.path.isfile(os.path.join(self.inbox, "images", "photo.png")))
        self.assertTrue(os.path.isfile(os.path.join(self.inbox, "audio", "song.mp3")))
        self.assertTrue(any(
            m.get("type") == "goal_plan_finished" and m.get("status") == "applied" for m in self.broadcasts
        ))
        lines = self._audit_lines()
        self.assertEqual(len(lines), 1)
        self.assertEqual(lines[0]["tool"], "apply_organise_moves")
        self.assertEqual(lines[0]["decision"], "approved")

    def test_decline_moves_nothing_and_audits(self):
        record = self._organise_plan()
        decided = self.backend.decide_goal_plan(record["id"], False)
        self.assertTrue(decided["ok"], decided)
        self.assertEqual(decided["status"], "declined")
        self.assertEqual(sorted(os.listdir(self.inbox)), ["notes.txt", "photo.png", "report.pdf", "song.mp3"])
        lines = self._audit_lines()
        self.assertEqual(len(lines), 1)
        self.assertEqual(lines[0]["decision"], "declined")

    def test_collision_gives_partially_applied_and_keeps_existing_file(self):
        record = self._organise_plan()
        _write(os.path.join(self.inbox, "documents", "report.pdf"), b"keep-me")
        decided = self.backend.decide_goal_plan(record["id"], True)
        self.assertTrue(decided["ok"], decided)
        self.assertEqual(decided["status"], "partially_applied")
        self.assertEqual(len(decided["appliedMoves"]), 3)
        self.assertEqual(len(decided["skippedMoves"]), 1)
        self.assertIn("already exists", decided["skippedMoves"][0]["reason"])
        with open(os.path.join(self.inbox, "documents", "report.pdf"), "rb") as fh:
            self.assertEqual(fh.read(), b"keep-me")
        self.assertTrue(os.path.isfile(os.path.join(self.inbox, "report.pdf")))

    def test_decide_errors(self):
        record = self._organise_plan()
        # Unknown id.
        res = self.backend.decide_goal_plan("gp_nope", True)
        self.assertFalse(res["ok"])
        self.assertIn("unknown goal plan id", res["error"])
        # Non-bool approved is rejected, not coerced ("false" is truthy).
        res = self.backend.decide_goal_plan(record["id"], "false")
        self.assertFalse(res["ok"])
        self.assertIn("must be true or false", res["error"])
        self.assertEqual(self.backend.get_goal_plan(record["id"])["status"], "awaiting_approval")
        # Deciding twice: the second decide finds the plan already decided.
        self.assertTrue(self.backend.decide_goal_plan(record["id"], False)["ok"])
        res = self.backend.decide_goal_plan(record["id"], True)
        self.assertFalse(res["ok"])
        self.assertIn("not awaiting approval", res["error"])
        self.assertIn("declined", res["error"])

    def test_non_organise_plan_cannot_be_decided(self):
        started = self.backend.start_goal_plan("research quantum computing")
        self.assertTrue(started["ok"], started)
        record = self._wait_for(started["planId"])
        self.assertEqual(record["status"], "completed")
        res = self.backend.decide_goal_plan(record["id"], True)
        self.assertFalse(res["ok"])
        self.assertIn("not awaiting approval", res["error"])
        self.assertIn("completed", res["error"])

    def test_full_access_auto_applies_without_waiting(self):
        self.backend.settings.approval_level = "full_access"
        record = self._organise_plan()
        self.assertEqual(record["status"], "applied")
        self.assertEqual(record["decision"], "auto_allowed")
        self.assertEqual(len(record["appliedMoves"]), 4)
        self.assertTrue(os.path.isfile(os.path.join(self.inbox, "documents", "report.pdf")))
        lines = self._audit_lines()
        self.assertEqual(len(lines), 1)
        self.assertEqual(lines[0]["decision"], "auto_allowed")


class TestListGoalPlans(_GoalPlanBackendHarness):
    """Run 28: `list_goal_plans` — the dashboard panel's source.

    The panel needs every recent plan (not just ids the tab already
    knows, so a reload still shows an awaiting plan), newest first, and
    without the full report payload — status + move lists only.
    """

    def test_empty_list(self):
        backend = object.__new__(RosePcBackend)
        backend._goal_plans = {}
        backend._goal_plans_lock = threading.Lock()
        self.assertEqual(backend.list_goal_plans(), {"ok": True, "plans": []})

    def test_list_has_plan_without_report_newest_first_and_reflects_decision(self):
        # Two organise plans, started one after the other.
        first = self._organise_plan()
        second = self._organise_plan()
        listed = self.backend.list_goal_plans()
        self.assertTrue(listed["ok"])
        plans = listed["plans"]
        self.assertEqual(len(plans), 2)
        # Newest first.
        self.assertEqual(plans[0]["id"], second["id"])
        self.assertEqual(plans[1]["id"], first["id"])
        # The full report is stripped — the panel never shows it and it
        # can hold research text; status + move lists are what remain.
        for plan in plans:
            self.assertNotIn("report", plan)
            self.assertEqual(plan["status"], "awaiting_approval")
            self.assertEqual(len(plan["pendingMoves"]), 4)
            self.assertEqual(plan["pendingTarget"], self.inbox)
        # A decide is reflected in the next list read.
        self.assertTrue(self.backend.decide_goal_plan(second["id"], True)["ok"])
        listed = self.backend.list_goal_plans()["plans"]
        self.assertEqual(listed[0]["status"], "applied")
        self.assertEqual(len(listed[0]["appliedMoves"]), 4)
        self.assertEqual(listed[1]["status"], "awaiting_approval")


class TestGoalPlanResultSummary(_GoalPlanBackendHarness):
    """Run 29: finished non-organise plans carry a compact result summary
    in the record (and therefore in the list) — the panel can show what
    the plan produced instead of just its status."""

    def _run_plan(self, goal):
        started = self.backend.start_goal_plan(goal)
        self.assertTrue(started["ok"], started)
        return self._wait_for(started["planId"])

    def test_research_plan_carries_summary_in_record_and_list(self):
        record = self._run_plan("research quantum computing")
        self.assertEqual(record["status"], "completed")
        summary = record.get("resultSummary")
        self.assertIsNotNone(summary)
        self.assertEqual(summary["kind"], "research")
        self.assertIn("Summary: quantum computing", summary["text"])
        self.assertIn("Quantum computing uses qubits", summary["text"])
        self.assertEqual(summary["detail"], "2 facts")
        # The list carries the same summary — and still no full report.
        listed = self.backend.list_goal_plans()["plans"]
        self.assertEqual(len(listed), 1)
        self.assertNotIn("report", listed[0])
        self.assertEqual(listed[0].get("resultSummary"), summary)

    def test_summarise_plan_carries_summary(self):
        record = self._run_plan("write a summary of quantum computing")
        self.assertEqual(record["status"], "completed")
        summary = record.get("resultSummary")
        self.assertIsNotNone(summary)
        self.assertEqual(summary["kind"], "summary")
        self.assertIn("Summary: quantum computing", summary["text"])
        self.assertIn("Quantum computing uses qubits", summary["text"])
        self.assertIn("key points", summary["detail"])
        self.assertGreaterEqual(int(summary["detail"].split()[0]), 1)

    def test_write_plan_carries_file_summary_and_file_exists(self):
        record = self._run_plan("write a guide to quantum computing")
        self.assertEqual(record["status"], "completed")
        summary = record.get("resultSummary")
        self.assertIsNotNone(summary)
        self.assertEqual(summary["kind"], "file")
        self.assertTrue(summary["text"].startswith("# guide to quantum computing"), summary["text"][:80])
        basename, _, size = summary["detail"].partition(" · ")
        self.assertTrue(basename.endswith(".md"), summary["detail"])
        self.assertIn("bytes", size)
        # The named file really is on disk under the workspace.
        import glob

        found = glob.glob(os.path.join(self.tmp.name, "**", basename), recursive=True)
        self.assertEqual(len(found), 1)
        self.assertGreater(os.path.getsize(found[0]), 0)

    def test_download_plan_carries_download_summary(self):
        self.engine.step_handlers.fetch_fn = lambda url: b"PDFBYTES"
        record = self._run_plan("download https://example.com/report.pdf")
        self.assertEqual(record["status"], "completed")
        summary = record.get("resultSummary")
        self.assertIsNotNone(summary)
        self.assertEqual(summary["kind"], "download")
        self.assertEqual(summary["text"], "report.pdf")
        self.assertEqual(summary["detail"], "8 bytes · verified")

    def test_compare_plan_carries_summary_in_record_and_list(self):
        self.engine.step_handlers.search_fn = _canned_search(_CANNED_COMPARE)
        record = self._run_plan("compare Gemini 4 with Claude Opus")
        self.assertEqual(record["status"], "completed")
        summary = record.get("resultSummary")
        self.assertIsNotNone(summary)
        self.assertEqual(summary["kind"], "compare")
        self.assertIn("Comparison: Gemini 4 vs Claude Opus", summary["text"])
        self.assertIn("Gemini 4 is fast and cheap.", summary["text"])
        self.assertEqual(summary["detail"], "1 vs 1 points")
        listed = self.backend.list_goal_plans()["plans"]
        self.assertEqual(len(listed), 1)
        self.assertNotIn("report", listed[0])
        self.assertEqual(listed[0].get("resultSummary"), summary)

    def test_organise_plan_has_no_result_summary(self):
        record = self._organise_plan()
        self.assertEqual(record["status"], "awaiting_approval")
        self.assertNotIn("resultSummary", record)
        listed = self.backend.list_goal_plans()["plans"]
        self.assertEqual(len(listed), 1)
        self.assertNotIn("resultSummary", listed[0])

    def test_failed_plan_has_no_result_summary(self):
        record = self._run_plan("flibberty gibbet zzz")
        self.assertEqual(record["status"], "failed")
        self.assertNotIn("resultSummary", record)


class TestPlanResultSummaryHelper(unittest.TestCase):
    """Run 29: `_plan_result_summary` / `_format_bytes` on their own —
    malformed reports, truncation, and the unverified fall-throughs."""

    def test_malformed_reports_yield_none(self):
        helper = RosePcBackend._plan_result_summary
        for bad in (None, "nope", 42, {}, {"results": None}, {"results": "x"}, {"results": {}}):
            self.assertIsNone(helper(bad), bad)
        # Organise-only results are not a summary (the moves are).
        self.assertIsNone(helper({"results": {"apply_changes": {"applied": False, "plannedMoves": []}}}))
        # A blank summary is not a summary either.
        self.assertIsNone(helper({"results": {"write_summary": {"summary": "   ", "factCount": 0}}}))
        # Unverified file/download steps are not summaries.
        self.assertIsNone(helper({"results": {"verify_file": {"verified": False, "path": "/x.md"}}}))
        self.assertIsNone(helper({"results": {"verify_download": {"verified": False, "path": "/x.pdf"}}}))

    def test_research_text_is_capped_at_600_chars(self):
        long_text = "x" * 700
        summary = RosePcBackend._plan_result_summary(
            {"results": {"write_summary": {"summary": long_text, "factCount": 3}}}
        )
        self.assertEqual(summary["kind"], "research")
        self.assertEqual(len(summary["text"]), 600)
        self.assertEqual(summary["detail"], "3 facts")

    def test_compare_summary_uses_present_comparison(self):
        summary = RosePcBackend._plan_result_summary(
            {
                "results": {
                    "present_comparison": {
                        "summary": "Comparison: Gemini 4 vs Claude Opus\n\nGemini 4:\n- fast",
                        "sideACount": 2,
                        "sideBCount": 1,
                    }
                }
            }
        )
        self.assertEqual(summary["kind"], "compare")
        self.assertIn("Comparison: Gemini 4 vs Claude Opus", summary["text"])
        self.assertEqual(summary["detail"], "2 vs 1 points")
        # A comparison with no rendered text is not a summary.
        self.assertIsNone(
            RosePcBackend._plan_result_summary({"results": {"present_comparison": {"sideACount": 1}}})
        )

    def test_file_summary_uses_preview_and_basename(self):
        summary = RosePcBackend._plan_result_summary(
            {"results": {"verify_file": {"verified": True, "path": "/notes/guide.md", "bytes": 2048, "preview": "# guide\n\nhello"}}}
        )
        self.assertEqual(summary["kind"], "file")
        self.assertEqual(summary["text"], "# guide\n\nhello")
        self.assertEqual(summary["detail"], "guide.md · 2.0 KB")
        # No preview: the filename stands in as the text.
        summary = RosePcBackend._plan_result_summary(
            {"results": {"verify_file": {"verified": True, "path": "/notes/guide.md", "bytes": 10, "preview": "  "}}}
        )
        self.assertEqual(summary["text"], "guide.md")

    def test_format_bytes(self):
        fmt = RosePcBackend._format_bytes
        self.assertEqual(fmt(0), "0 bytes")
        self.assertEqual(fmt(1), "1 byte")
        self.assertEqual(fmt(999), "999 bytes")
        self.assertEqual(fmt(1536), "1.5 KB")
        self.assertEqual(fmt(2_500_000), "2.4 MB")
        self.assertEqual(fmt("garbage"), "")
        self.assertEqual(fmt(None), "")


class TestGetGoalPlanFullReport(_GoalPlanBackendHarness):
    """Run 30: `get_goal_plan` is the full-report viewer's source — the
    single-plan GET carries the whole planner report (steps, replans,
    confidences, full step results), while the list strips it. The panel
    fetches this per plan; these tests pin the contract it renders."""

    def _run_plan(self, goal):
        started = self.backend.start_goal_plan(goal)
        self.assertTrue(started["ok"], started)
        return self._wait_for(started["planId"])

    def _report_for(self, goal):
        record = self._run_plan(goal)
        res = self.backend.get_goal_plan(record["id"])
        self.assertTrue(res["ok"], res)
        self.assertIsInstance(res.get("report"), dict)
        return record, res["report"]

    def test_research_plan_report_has_steps_confidences_and_full_results(self):
        record, report = self._report_for("research quantum computing")
        self.assertEqual(record["status"], "completed")
        self.assertEqual(report["status"], "completed")
        self.assertEqual(report["plan"], "research quantum computing")
        # Decomposition — the header line the viewer shows.
        self.assertEqual(report["decomposition"]["source"], "template")
        self.assertEqual(report["decomposition"]["confidence"], 0.85)
        # Every template step ran ok, with a stated confidence and provider.
        self.assertEqual(
            [s["name"] for s in report["steps"]],
            ["gather_sources", "extract_facts", "write_summary"],
        )
        for step in report["steps"]:
            self.assertEqual(step["status"], "ok")
            self.assertIsInstance(step["confidence"], float)
            self.assertGreaterEqual(step["confidence"], 0)
            self.assertLessEqual(step["confidence"], 1)
            self.assertTrue(step["provider"])
        # Confidence summary + no replans on a clean run.
        self.assertIsInstance(report["minConfidence"], float)
        self.assertIsInstance(report["meanConfidence"], float)
        self.assertEqual(report["lowConfidenceSteps"], [])
        self.assertEqual(report["replans"], [])
        # Full step results — the whole point of the viewer: the summary
        # step's complete text (not the list's 600-char cap) and the facts
        # from both canned sources.
        summary = report["results"]["write_summary"]
        self.assertIn("Quantum computing uses qubits", summary["summary"])
        self.assertIn("Superposition lets a qubit be 0 and 1 at once", summary["summary"])
        self.assertEqual(summary["factCount"], 2)
        self.assertEqual(report["results"]["extract_facts"]["factCount"], 2)
        # The list still strips the report — the single GET is the only
        # place the panel can get it.
        listed = self.backend.list_goal_plans()["plans"]
        self.assertEqual(len(listed), 1)
        self.assertNotIn("report", listed[0])

    def test_organise_plan_report_has_dry_run_steps(self):
        record = self._organise_plan()
        report = self.backend.get_goal_plan(record["id"]).get("report")
        self.assertIsInstance(report, dict)
        self.assertEqual(
            [s["name"] for s in report["steps"]],
            ["scan_target", "group_items", "apply_changes", "verify_result"],
        )
        apply_step = [s for s in report["steps"] if s["name"] == "apply_changes"][0]
        self.assertEqual(apply_step["status"], "ok")
        self.assertEqual(len(report["results"]["apply_changes"]["plannedMoves"]), 4)
        self.assertFalse(report["results"]["apply_changes"]["applied"])

    def test_write_plan_report_has_full_draft_not_just_preview(self):
        record, report = self._report_for("write a guide to quantum computing")
        self.assertEqual(record["status"], "completed")
        draft = report["results"]["draft_content"]
        self.assertIn("# guide to quantum computing", draft["content"])
        self.assertEqual(draft["confidence"], 0.5)
        # The 0.5-confidence draft is flagged low-confidence in the report.
        self.assertIn("draft_content", report["lowConfidenceSteps"])
        verify = report["results"]["verify_file"]
        self.assertTrue(verify["verified"])
        self.assertTrue(verify["preview"].startswith("# guide to quantum computing"))

    def test_failed_plan_report_has_empty_steps_and_error(self):
        record, report = self._report_for("flibberty gibbet zzz")
        self.assertEqual(record["status"], "failed")
        self.assertEqual(report["status"], "failed")
        self.assertEqual(report["steps"], [])
        self.assertTrue(report["error"])

    def test_unknown_plan_id_has_no_report(self):
        res = self.backend.get_goal_plan("gp_nope")
        self.assertFalse(res["ok"])
        self.assertIn("unknown goal plan id", res["error"])


class TestGoalPlanLiveProgress(_GoalPlanBackendHarness):
    """Run 31: a running plan's live step progress — the record carries a
    compact ``progress`` (total / current step / per-step status) that the
    list endpoint keeps (it strips only the full report), and every step
    transition is also broadcast as ``goal_plan_progress`` so the panel
    updates without polling."""

    def _run_plan(self, goal):
        started = self.backend.start_goal_plan(goal)
        self.assertTrue(started["ok"], started)
        return started["planId"], self._wait_for(started["planId"])

    def test_research_plan_progress_final_state_in_record_and_list(self):
        plan_id, record = self._run_plan("research quantum computing")
        self.assertEqual(record["status"], "completed")
        progress = record.get("progress")
        self.assertIsInstance(progress, dict)
        self.assertEqual(progress["total"], 3)
        self.assertIsNone(progress["currentStep"])
        self.assertEqual(
            [s["name"] for s in progress["steps"]],
            ["gather_sources", "extract_facts", "write_summary"],
        )
        for step in progress["steps"]:
            self.assertEqual(step["status"], "ok")
            self.assertEqual(step["attempts"], 1)
            self.assertIsInstance(step["confidence"], float)
        # Run 32: each finished step carries its latency — the same
        # number the finished report stores for that step.
        report_steps = record["report"]["steps"]
        for step, report_step in zip(progress["steps"], report_steps):
            self.assertIsInstance(step.get("latencyMs"), float)
            self.assertGreaterEqual(step["latencyMs"], 0.0)
            self.assertEqual(step["latencyMs"], report_step["latencyMs"])
        # Run 33: a finished step's start stamp is cleared — its time is
        # now `latencyMs`; a stale start must never linger on a finished
        # step (e.g. after a re-list).
        self.assertTrue(all(s.get("startedAtMs") is None for s in progress["steps"]))
        # The list carries the same progress — and still no full report.
        listed = self.backend.list_goal_plans()["plans"]
        self.assertEqual(len(listed), 1)
        self.assertNotIn("report", listed[0])
        self.assertEqual(listed[0].get("progress"), progress)
        # And the step transitions were broadcast live.
        progress_msgs = [b for b in self.broadcasts if b.get("type") == "goal_plan_progress"]
        self.assertTrue(progress_msgs, "no goal_plan_progress broadcast")
        self.assertTrue(all(b.get("planId") == plan_id for b in progress_msgs))
        self.assertEqual(progress_msgs[-1]["progress"], progress)
        self.assertTrue(any(b["type"] == "goal_plan_finished" for b in self.broadcasts))

    def test_progress_visible_mid_run(self):
        # Slow the first step down so the plan is observably mid-flight.
        orig_search = self.engine.step_handlers.search_fn

        def slow_search(topic):
            time.sleep(0.8)
            return orig_search(topic)

        self.engine.step_handlers.search_fn = slow_search
        before_ms = int(time.time() * 1000)
        started = self.backend.start_goal_plan("research quantum computing")
        self.assertTrue(started["ok"], started)
        plan_id = started["planId"]
        # Poll until the first step shows running (or the plan finishes,
        # which would mean the window was missed — fail, don't pass).
        deadline = time.time() + 3.0
        seen_running = None
        while time.time() < deadline:
            record = self.backend.get_goal_plan(plan_id)
            progress = record.get("progress") or {}
            if progress.get("currentStep") == "gather_sources":
                seen_running = progress
                break
            if record.get("status") != "running":
                break
            time.sleep(0.02)
        self.assertIsNotNone(seen_running, "never observed gather_sources running")
        self.assertEqual(seen_running["total"], 3)
        self.assertEqual(seen_running["steps"][0]["status"], "running")
        self.assertEqual(seen_running["steps"][1]["status"], "pending")
        self.assertEqual(seen_running["steps"][2]["status"], "pending")
        # Run 32: mid-run no step has a latency yet — the running step is
        # still timing, the pending ones have not started.
        self.assertTrue(all(s.get("latencyMs") is None for s in seen_running["steps"]))
        # Run 33: mid-run the running step carries its start stamp (the
        # panel ticks the live elapsed from it) and the pending steps
        # carry none; the stamp is from this run, seconds old at most.
        running_stamp = seen_running["steps"][0].get("startedAtMs")
        self.assertIsInstance(running_stamp, int)
        self.assertGreaterEqual(running_stamp, before_ms)
        self.assertLessEqual(running_stamp, int(time.time() * 1000))
        self.assertLess(int(time.time() * 1000) - running_stamp, 3000)
        self.assertTrue(all(s.get("startedAtMs") is None for s in seen_running["steps"][1:]))
        # And the step_started broadcast carried the same stamp.
        started_msgs = [
            b
            for b in self.broadcasts
            if b.get("type") == "goal_plan_progress"
            and b.get("progress", {}).get("currentStep") == "gather_sources"
        ]
        self.assertTrue(started_msgs, "no broadcast with gather_sources running")
        self.assertEqual(started_msgs[0]["progress"]["steps"][0].get("startedAtMs"), running_stamp)
        self.assertTrue(
            any(b.get("type") == "goal_plan_progress" for b in self.broadcasts),
            "no live progress broadcast mid-run",
        )
        record = self._wait_for(plan_id)
        self.assertEqual(record["status"], "completed")
        self.assertTrue(all(s["status"] == "ok" for s in record["progress"]["steps"]))
        # Run 33: once finished, the start stamps are cleared (latencyMs
        # carries the time now).
        self.assertTrue(all(s.get("startedAtMs") is None for s in record["progress"]["steps"]))

    def test_first_step_failure_marks_rest_not_run(self):
        def failing_search(topic):
            raise RuntimeError("search is down")

        self.engine.step_handlers.search_fn = failing_search
        plan_id, record = self._run_plan("research quantum computing")
        self.assertEqual(record["status"], "failed")
        progress = record.get("progress")
        self.assertEqual(progress["total"], 3)
        self.assertEqual(progress["steps"][0]["status"], "failed")
        # Default retries=1 -> two attempts on the failing step.
        self.assertEqual(progress["steps"][0]["attempts"], 2)
        self.assertEqual(progress["steps"][1]["status"], "not_run")
        self.assertEqual(progress["steps"][2]["status"], "not_run")
        self.assertIsNone(progress["currentStep"])
        # Run 32: the failed step reports the time it spent failing; the
        # steps that never ran report 0.0.
        self.assertIsInstance(progress["steps"][0].get("latencyMs"), float)
        self.assertGreaterEqual(progress["steps"][0]["latencyMs"], 0.0)
        self.assertEqual(progress["steps"][1].get("latencyMs"), 0.0)
        self.assertEqual(progress["steps"][2].get("latencyMs"), 0.0)
        # Run 33: no start stamp survives on any finished step — the
        # failed one finished (latencyMs above), the others never started.
        self.assertTrue(all(s.get("startedAtMs") is None for s in progress["steps"]))

    def test_undecomposable_goal_has_no_progress(self):
        plan_id, record = self._run_plan("flibberty gibbet zzz")
        self.assertEqual(record["status"], "failed")
        self.assertIsNone(record.get("progress"))
        self.assertFalse(any(b.get("type") == "goal_plan_progress" for b in self.broadcasts))


if __name__ == "__main__":
    unittest.main()
