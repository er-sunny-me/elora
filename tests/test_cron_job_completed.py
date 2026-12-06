"""Tests for Run 87 — cron job outcome hook event ``cron:job:completed``
(Run 85 limitation (46) fixed; OpenClaw has no such hook — its run
outcomes go to failure alerts and finished notifications instead).

``cron:job:triggered`` only says a job fired (it is emitted when
``on_trigger`` returns), so a macro that errored or a Mercury
submission that was refused still looked like a success. ``completed``
is emitted at the app record point — the only place the real outcome
is known — with ``ok`` + the recorded outcome label, so a hook can
count real successes and failures.

Covers the outcome classifier (fail-closed: unknown labels count as
failures), the new event name + sanitized payload (no instruction
text ever reaches a hook), the KNOWN_EVENTS entry + ``cron:*``
dispatch, and the bundled cron-logger hook's new ``ok`` / ``outcome``
fields. The one-line app.py wiring (emit after ``record_cron_run``,
fire-and-forget via the same ``_dispatch_hook(background=True)`` path
Run 85's scheduler wiring uses) is verified by code review: the
backend cannot be imported on this Linux box (PortAudio), same as
Runs 85/86 (their limitation (48)).
"""

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.intelligence.hooks import HookRegistry, KNOWN_EVENTS  # noqa: E402
from src.memory.cron_events import (  # noqa: E402
    CRON_JOB_COMPLETED,
    CRON_JOB_TRIGGERED,
    classify_trigger_outcome,
    job_event_payload,
)


def _job():
    return {
        "id": 7,
        "title": "Call mum",
        "schedule_type": "daily",
        "instruction": "SECRET-INSTRUCTION-DO-NOT-LEAK",
        "is_retry": False,
    }


class TestClassifyTriggerOutcome(unittest.TestCase):
    def test_all_five_success_labels_are_ok(self):
        for outcome in (
            "Reminder triggered",
            "Macro executed",
            "Action executed",
            "Sent to live session",
            "Submitted to Mercury",
        ):
            with self.subTest(outcome=outcome):
                self.assertTrue(classify_trigger_outcome(outcome))

    def test_macro_failure_with_error_text_is_not_ok(self):
        # The failure label carries the macro's error list as a suffix.
        self.assertFalse(
            classify_trigger_outcome(
                "Macro failed (step 2: file not found; step 3: timeout)"
            )
        )

    def test_action_and_submission_failures_are_not_ok(self):
        self.assertFalse(classify_trigger_outcome("Action failed"))
        self.assertFalse(classify_trigger_outcome("Submission failed"))

    def test_unknown_and_empty_labels_fail_closed(self):
        # A future run that adds a new outcome label without updating
        # the success set must be counted as a failure, never silently
        # reported as a success.
        for outcome in ("", "Done", "Macro executed successfully"):
            with self.subTest(outcome=outcome):
                self.assertFalse(classify_trigger_outcome(outcome))

    def test_classification_is_exact_match(self):
        # Same words, different case or extra text: not a known label.
        self.assertFalse(classify_trigger_outcome("macro executed"))
        self.assertFalse(classify_trigger_outcome("Reminder triggered!"))


class TestCompletedEventPayload(unittest.TestCase):
    def test_event_name(self):
        self.assertEqual(CRON_JOB_COMPLETED, "cron:job:completed")

    def test_success_payload_is_exact_and_sanitized(self):
        payload = job_event_payload(
            _job(), ok=True, outcome="Macro executed"
        )
        self.assertEqual(
            payload,
            {
                "jobId": 7,
                "title": "Call mum",
                "scheduleType": "daily",
                "isRetry": False,
                "ok": True,
                "outcome": "Macro executed",
            },
        )
        self.assertNotIn(
            "SECRET-INSTRUCTION-DO-NOT-LEAK", json.dumps(payload)
        )

    def test_failure_payload_carries_ok_false(self):
        payload = job_event_payload(
            _job(), ok=False, outcome="Macro failed (step 2: timeout)"
        )
        self.assertEqual(payload["ok"], False)
        self.assertEqual(payload["outcome"], "Macro failed (step 2: timeout)")
        self.assertNotIn(
            "SECRET-INSTRUCTION-DO-NOT-LEAK", json.dumps(payload)
        )


class TestCompletedRegistry(unittest.TestCase):
    def test_completed_is_a_known_event(self):
        self.assertIn(CRON_JOB_COMPLETED, KNOWN_EVENTS)

    def test_cron_family_pattern_dispatches_completed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            folder = root / "completed-watcher"
            folder.mkdir()
            (folder / "HOOK.md").write_text(
                "---\nname: completed-watcher\ndescription: test hook\n"
                "events: [cron:*]\n---\n\n# test hook\n",
                encoding="utf-8",
            )
            (folder / "hook.py").write_text(
                "def handle(event, payload):\n"
                "    return {'seen': event, 'ok': payload.get('ok')}\n",
                encoding="utf-8",
            )
            reg = HookRegistry(
                dirs=[str(root)], workspace_opt_in=["completed-watcher"]
            )
            reg.discover()
            self.assertEqual(reg.errors, {})
            res = reg.dispatch(
                CRON_JOB_COMPLETED,
                {"jobId": 7, "ok": True, "outcome": "Macro executed"},
            )
            self.assertEqual(res["handled"], 1)
            self.assertEqual(
                res["results"][0]["result"],
                {"seen": CRON_JOB_COMPLETED, "ok": True},
            )
            # A non-cron event does not reach the cron watcher.
            res = reg.dispatch("session:start", {})
            self.assertEqual(res["handled"], 0)

    def test_exact_completed_subscription_ignores_triggered(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            folder = root / "completed-only"
            folder.mkdir()
            (folder / "HOOK.md").write_text(
                "---\nname: completed-only\ndescription: test hook\n"
                "events: [cron:job:completed]\n---\n\n# test hook\n",
                encoding="utf-8",
            )
            (folder / "hook.py").write_text(
                "def handle(event, payload):\n"
                "    return {'seen': event}\n",
                encoding="utf-8",
            )
            reg = HookRegistry(
                dirs=[str(root)], workspace_opt_in=["completed-only"]
            )
            reg.discover()
            self.assertEqual(reg.errors, {})
            res = reg.dispatch(CRON_JOB_TRIGGERED, {"jobId": 7})
            self.assertEqual(res["handled"], 0)
            res = reg.dispatch(
                CRON_JOB_COMPLETED,
                {"jobId": 7, "ok": False, "outcome": "Action failed"},
            )
            self.assertEqual(res["handled"], 1)


class TestBundledCronLoggerCompleted(unittest.TestCase):
    def test_completed_line_has_ok_and_outcome_without_title_text(self):
        with tempfile.TemporaryDirectory() as tmp:
            reg = HookRegistry(log_dir=tmp)
            reg.discover()
            self.assertIn("cron-logger", [h["name"] for h in reg.list()])
            res = reg.dispatch(
                CRON_JOB_COMPLETED,
                {
                    "jobId": 7,
                    "title": "Call mum about the trip",
                    "scheduleType": "daily",
                    "isRetry": False,
                    "ok": True,
                    "outcome": "Macro executed",
                },
            )
            self.assertEqual(res["handled"], 1)
            lines = (Path(tmp) / "hooks.jsonl").read_text(
                encoding="utf-8"
            ).strip().splitlines()
            self.assertEqual(len(lines), 1)
            entry = json.loads(lines[0])
            self.assertEqual(entry["event"], CRON_JOB_COMPLETED)
            self.assertEqual(entry["jobId"], 7)
            self.assertEqual(entry["ok"], True)
            self.assertEqual(entry["outcome"], "Macro executed")
            self.assertEqual(entry["titleLength"], len("Call mum about the trip"))
            blob = json.dumps(entry)
            self.assertNotIn("Call mum about the trip", blob)

    def test_failed_completed_line_keeps_ok_false(self):
        with tempfile.TemporaryDirectory() as tmp:
            reg = HookRegistry(log_dir=tmp)
            reg.discover()
            reg.dispatch(
                CRON_JOB_COMPLETED,
                {
                    "jobId": 7,
                    "title": "Call mum",
                    "scheduleType": "daily",
                    "isRetry": True,
                    "ok": False,
                    "outcome": "Submission failed",
                },
            )
            entry = json.loads(
                (Path(tmp) / "hooks.jsonl").read_text(encoding="utf-8").strip()
            )
            self.assertEqual(entry["ok"], False)
            self.assertEqual(entry["outcome"], "Submission failed")
            self.assertEqual(entry["isRetry"], True)


if __name__ == "__main__":
    unittest.main()
