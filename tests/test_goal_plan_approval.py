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
"""
import json
import os
import sys
import tempfile
import threading
import time
import types
import unittest

from approval import ApprovalAudit
from intelligence.step_handlers import StepHandlerRegistry
from memory_store import MemoryVectorStore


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
    from app import RosePcBackend as _Backend

    RosePcBackend = _Backend


def tearDownModule():
    # Evict app + audio_engine too: they bind to the stub at import time,
    # and later files (test_local_mic_input, test_local_speaker_playback)
    # install their own working fake sounddevice — a cached app bound to
    # this bare stub would leave their engine unable to start. Same
    # eviction pattern as test_local_mic_input.py.
    for name in ("app", "audio_engine", "sounddevice"):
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
            from intelligence.engine import UserIntelligenceEngine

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


if __name__ == "__main__":
    unittest.main()
