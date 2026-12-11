"""Approval popup queue: one visible at a time, identical requests share
one popup, routine browser tools can be allowed for the session, declines
cool down instead of re-prompting. Regression for the background popup
pile-up X reported on 2026-12-11."""
import sys
import threading
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from src.core.approval import ApprovalDialog


class FakeDialog(ApprovalDialog):
    def __init__(self, answer="approved", delay=0.05):
        super().__init__()
        self.answer = answer
        self.delay = delay
        self.shown = []
        self.concurrent = 0
        self.max_concurrent = 0
        self._count_lock = threading.Lock()

    def _show_once(self, name, preview, notify, timeout, signal):
        with self._count_lock:
            self.shown.append(name)
            self.concurrent += 1
            self.max_concurrent = max(self.max_concurrent, self.concurrent)
        time.sleep(self.delay)
        with self._count_lock:
            self.concurrent -= 1
        return self.answer


class TestApprovalQueue(unittest.TestCase):
    def test_identical_concurrent_requests_share_one_popup(self):
        gate = FakeDialog()
        results = []
        threads = [
            threading.Thread(target=lambda: results.append(
                gate.ask("browser_click", {"target": "@e2"}, lambda _: None)))
            for _ in range(5)
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join(5)
        self.assertEqual(results, ["approved"] * 5)
        self.assertEqual(len(gate.shown), 1)

    def test_different_requests_queue_one_at_a_time(self):
        gate = FakeDialog()
        results = []
        threads = [
            threading.Thread(target=lambda i=i: results.append(
                gate.ask("browser_click", {"target": f"@e{i}"}, lambda _: None)))
            for i in range(4)
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join(5)
        self.assertEqual(sorted(results), ["approved"] * 4)
        self.assertEqual(len(gate.shown), 4)
        self.assertEqual(gate.max_concurrent, 1)

    def test_session_remember_routine_browser_tool(self):
        gate = FakeDialog()
        self.assertEqual(
            gate.ask("browser_drag", {"target": "@e1"}, lambda _: None, remember=True),
            "approved")
        # Different target, same tool: no second popup this session.
        self.assertEqual(
            gate.ask("browser_drag", {"target": "@e9"}, lambda _: None, remember=True),
            "approved")
        self.assertEqual(len(gate.shown), 1)
        # Without remember (ask level), it prompts again.
        self.assertEqual(
            gate.ask("browser_drag", {"target": "@e9"}, lambda _: None),
            "approved")
        self.assertEqual(len(gate.shown), 2)

    def test_destructive_never_remembered(self):
        gate = FakeDialog()
        for _ in range(2):
            self.assertEqual(
                gate.ask("delete_memory", {"id": 1}, lambda _: None, remember=True),
                "approved")
        self.assertEqual(len(gate.shown), 2)

    def test_decline_cooldown_blocks_instant_retry_popup(self):
        gate = FakeDialog(answer="declined")
        self.assertEqual(
            gate.ask("run_powershell", {"command": "echo hi"}, lambda _: None),
            "declined")
        self.assertEqual(
            gate.ask("run_powershell", {"command": "echo hi"}, lambda _: None),
            "declined")
        self.assertEqual(len(gate.shown), 1)


if __name__ == "__main__":
    unittest.main()
