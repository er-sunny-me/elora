"""Tests for Run 85 — cron job lifecycle hook events (OpenClaw has none).

Covers the scheduler's four new events (triggered / skipped / retry /
failed), the sanitized payload (no instruction text ever reaches a
hook), the best-effort sink (a throwing sink never breaks the batch),
the new KNOWN_EVENTS names, and the bundled cron-logger hook.
"""

import json
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.intelligence.hooks import HookRegistry, KNOWN_EVENTS  # noqa: E402
from src.memory.cron_retry import OUTCOME_FAILED, OUTCOME_RETRY_SCHEDULED  # noqa: E402
from src.memory.cron_scheduler import (  # noqa: E402
    CRON_JOB_FAILED,
    CRON_JOB_RETRY,
    CRON_JOB_SKIPPED,
    CRON_JOB_TRIGGERED,
    SKIPPED_OUTSIDE_ACTIVE_HOURS,
    PcCronScheduler,
)


def _dt(hour, minute=0):
    return datetime(2026, 12, 7, hour, minute)


class _ScriptedStore:
    """Store double with retry bookkeeping, returning scripted polls."""

    def __init__(self, script):
        self.script = list(script)
        self.recorded = []
        self.scheduled = []  # (job_id, delay_ms)
        self.cleared = []
        self.toggled = []
        self.retry_counts = {}

    def poll_due_jobs(self):
        if self.script:
            return [dict(j) for j in self.script.pop(0)]
        return []

    def record_cron_run(self, job_id, outcome):
        self.recorded.append((job_id, outcome))

    def schedule_retry(self, job_id, delay_ms, now_ms=None):
        count = self.retry_counts.get(job_id, 0) + 1
        self.retry_counts[job_id] = count
        self.scheduled.append((job_id, delay_ms))
        return count

    def clear_retry(self, job_id):
        self.cleared.append(job_id)
        self.retry_counts.pop(job_id, None)

    def toggle_cron_job(self, job_id, enabled):
        self.toggled.append((job_id, enabled))
        return True


def _job(job_id=1, title="Test job", schedule_type="daily", **extra):
    job = {
        "id": job_id,
        "title": title,
        "schedule_type": schedule_type,
        "retry_count": 0,
        "active_hours": None,
        "timezone": None,
        "instruction": "SECRET-INSTRUCTION-DO-NOT-LEAK",
    }
    job.update(extra)
    return job


class TestSchedulerCronEvents(unittest.TestCase):
    def setUp(self):
        self._schedulers = []

    def tearDown(self):
        for sched in self._schedulers:
            try:
                sched.stop(timeout=2.0)
            except Exception:
                pass

    def _run(self, jobs, on_trigger=None, now=None, alerts=None, on_event=None):
        """Run one scripted batch; return (events, store, sched)."""
        events = []
        done = threading.Event()
        if on_event is None:
            def on_event(event, payload):
                events.append((event, payload))
                done.set()
        store = _ScriptedStore([jobs])
        sched = PcCronScheduler(
            store,
            on_trigger or (lambda j: None),
            poll_interval_sec=0.05,
            now_fn=lambda: now or _dt(10, 0),
            on_permanent_failure=(
                (lambda j, c, a: alerts.append((j["id"], c, a)))
                if alerts is not None
                else None
            ),
            on_event=on_event,
        )
        self._schedulers.append(sched)
        sched.start()
        done.wait(2.0)
        time.sleep(0.3)
        sched.stop(timeout=2.0)
        return events, store, sched

    # --- triggered ----------------------------------------------------

    def test_trigger_success_fires_triggered_event(self):
        events, _, _ = self._run([_job()])
        self.assertEqual(len(events), 1)
        event, payload = events[0]
        self.assertEqual(event, CRON_JOB_TRIGGERED)
        self.assertEqual(
            payload,
            {"jobId": 1, "title": "Test job", "scheduleType": "daily",
             "isRetry": False},
        )

    def test_payload_never_carries_instruction_text(self):
        events, _, _ = self._run([_job()])
        blob = json.dumps(events)
        self.assertNotIn("SECRET-INSTRUCTION-DO-NOT-LEAK", blob)
        self.assertEqual(
            set(events[0][1]),
            {"jobId", "title", "scheduleType", "isRetry"},
        )

    def test_retry_trigger_marks_is_retry(self):
        events, _, _ = self._run([_job(is_retry=True)])
        self.assertEqual(events[0][0], CRON_JOB_TRIGGERED)
        self.assertTrue(events[0][1]["isRetry"])

    # --- skipped ------------------------------------------------------

    def test_once_skip_fires_skipped_event(self):
        # 03:00 is outside 08:00-22:00, so the one-shot job is skipped.
        job = _job(schedule_type="once", active_hours="08:00-22:00")
        events, store, _ = self._run([job], now=_dt(3, 0))
        self.assertEqual(len(events), 1)
        event, payload = events[0]
        self.assertEqual(event, CRON_JOB_SKIPPED)
        self.assertEqual(payload["reason"], "outside_active_hours")
        self.assertEqual(payload["activeHours"], "08:00-22:00")
        self.assertEqual(payload["jobId"], 1)
        self.assertEqual(payload["scheduleType"], "once")
        self.assertEqual(store.recorded, [(1, SKIPPED_OUTSIDE_ACTIVE_HOURS)])

    def test_recurring_skip_fires_event_too(self):
        # Before Run 85 a recurring skip left no trace at all except a
        # log line; now hooks see it.
        job = _job(schedule_type="daily", active_hours="08:00-22:00")
        events, store, _ = self._run([job], now=_dt(3, 0))
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0][0], CRON_JOB_SKIPPED)
        # Recurring skips are still not recorded in cron_runs (unchanged).
        self.assertEqual(store.recorded, [])

    def test_skip_clears_pending_retry_and_still_fires_event(self):
        job = _job(schedule_type="daily", active_hours="08:00-22:00",
                   is_retry=True)
        events, store, _ = self._run([job], now=_dt(3, 0))
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0][0], CRON_JOB_SKIPPED)
        self.assertEqual(store.cleared, [1])

    def test_inside_window_does_not_skip(self):
        events, _, _ = self._run(
            [_job(active_hours="08:00-22:00")], now=_dt(10, 0)
        )
        self.assertEqual(events[0][0], CRON_JOB_TRIGGERED)

    # --- retry / failed ------------------------------------------------

    def test_transient_failure_fires_retry_event(self):
        def on_trigger(j):
            raise RuntimeError("429 Too Many Requests")

        events, store, _ = self._run([_job()], on_trigger=on_trigger)
        self.assertEqual(len(events), 1)
        event, payload = events[0]
        self.assertEqual(event, CRON_JOB_RETRY)
        self.assertEqual(payload["category"], "rate_limit")
        self.assertEqual(payload["attempt"], 1)
        # Run 83: attempt 1 waits 30s +/- 25%.
        self.assertGreaterEqual(payload["delaySec"], 22)
        self.assertLessEqual(payload["delaySec"], 38)
        self.assertEqual(store.recorded, [(1, OUTCOME_RETRY_SCHEDULED)])
        self.assertEqual(len(store.scheduled), 1)

    def test_permanent_failure_fires_failed_event_and_alert(self):
        alerts = []

        def on_trigger(j):
            raise ValueError("permanent thing broke")

        events, store, _ = self._run(
            [_job()], on_trigger=on_trigger, alerts=alerts
        )
        self.assertEqual(len(events), 1)
        event, payload = events[0]
        self.assertEqual(event, CRON_JOB_FAILED)
        self.assertIsNone(payload["category"])
        self.assertEqual(payload["attempts"], 1)
        self.assertEqual(store.recorded, [(1, OUTCOME_FAILED)])
        self.assertEqual(alerts, [(1, None, 1)])

    def test_exhausted_retries_fire_failed_not_retry(self):
        def on_trigger(j):
            raise RuntimeError("429 Too Many Requests")

        job = _job(retry_count=3)
        events, store, _ = self._run([job], on_trigger=on_trigger)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0][0], CRON_JOB_FAILED)
        self.assertEqual(events[0][1]["attempts"], 4)
        self.assertEqual(store.scheduled, [])

    def test_failed_event_still_fires_when_alert_callback_raises(self):
        def on_trigger(j):
            raise ValueError("boom")

        def bad_alert(j, c, a):
            raise RuntimeError("alert exploded")

        events = []
        done = threading.Event()

        def on_event(event, payload):
            events.append((event, payload))
            done.set()

        store = _ScriptedStore([[_job()]])
        sched = PcCronScheduler(
            store, on_trigger, poll_interval_sec=0.05,
            now_fn=lambda: _dt(10, 0),
            on_permanent_failure=bad_alert, on_event=on_event,
        )
        self._schedulers.append(sched)
        sched.start()
        self.assertTrue(done.wait(2.0))
        time.sleep(0.3)
        sched.stop(timeout=2.0)
        self.assertEqual([e for e, _ in events], [CRON_JOB_FAILED])

    # --- best-effort sink ----------------------------------------------

    def test_event_sink_raising_does_not_break_batch(self):
        fired = []

        def on_trigger(j):
            fired.append(j["title"])

        def bad_sink(event, payload):
            raise RuntimeError("sink exploded")

        store = _ScriptedStore([[_job(1, "first"), _job(2, "second")]])
        sched = PcCronScheduler(
            store, on_trigger, poll_interval_sec=0.05,
            now_fn=lambda: _dt(10, 0), on_event=bad_sink,
        )
        self._schedulers.append(sched)
        sched.start()
        deadline = time.time() + 2.0
        while time.time() < deadline and len(fired) < 2:
            time.sleep(0.05)
        sched.stop(timeout=2.0)
        self.assertEqual(fired, ["first", "second"])

    def test_no_event_callback_is_fine(self):
        fired = []
        done = threading.Event()

        def on_trigger(j):
            fired.append(j["title"])
            done.set()

        store = _ScriptedStore([[_job()]])
        sched = PcCronScheduler(
            store, on_trigger, poll_interval_sec=0.05,
            now_fn=lambda: _dt(10, 0),
        )
        self._schedulers.append(sched)
        sched.start()
        self.assertTrue(done.wait(2.0))
        sched.stop(timeout=2.0)
        self.assertEqual(fired, ["Test job"])


# --- event names + registry -------------------------------------------


class TestCronEventNames(unittest.TestCase):
    def test_known_events_include_cron_family(self):
        for event in (
            CRON_JOB_TRIGGERED,
            CRON_JOB_SKIPPED,
            CRON_JOB_RETRY,
            CRON_JOB_FAILED,
        ):
            self.assertIn(event, KNOWN_EVENTS)

    def test_cron_family_pattern_validates_and_dispatches(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            folder = root / "cron-watcher"
            folder.mkdir()
            (folder / "HOOK.md").write_text(
                "---\nname: cron-watcher\ndescription: test hook\n"
                "events: [cron:*]\n---\n\n# test hook\n",
                encoding="utf-8",
            )
            (folder / "hook.py").write_text(
                "def handle(event, payload):\n"
                "    return {'seen': event, 'job': payload.get('jobId')}\n",
                encoding="utf-8",
            )
            reg = HookRegistry(
                dirs=[str(root)], workspace_opt_in=["cron-watcher"]
            )
            reg.discover()
            self.assertEqual(reg.errors, {})
            res = reg.dispatch(
                CRON_JOB_SKIPPED,
                {"jobId": 7, "reason": "outside_active_hours"},
            )
            self.assertEqual(res["handled"], 1)
            self.assertEqual(
                res["results"][0]["result"],
                {"seen": CRON_JOB_SKIPPED, "job": 7},
            )
            # A non-cron event does not reach the cron watcher.
            res = reg.dispatch("session:start", {})
            self.assertEqual(res["handled"], 0)

    def test_exact_cron_event_subscription(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            folder = root / "fail-watcher"
            folder.mkdir()
            (folder / "HOOK.md").write_text(
                "---\nname: fail-watcher\ndescription: test hook\n"
                "events: [cron:job:failed]\n---\n\n# test hook\n",
                encoding="utf-8",
            )
            (folder / "hook.py").write_text(
                "def handle(event, payload):\n    return {'failed': True}\n",
                encoding="utf-8",
            )
            reg = HookRegistry(
                dirs=[str(root)], workspace_opt_in=["fail-watcher"]
            )
            reg.discover()
            self.assertEqual(reg.errors, {})
            self.assertEqual(
                reg.dispatch(CRON_JOB_FAILED, {})["handled"], 1
            )
            self.assertEqual(
                reg.dispatch(CRON_JOB_TRIGGERED, {})["handled"], 0
            )


# --- Run 110: skipped event carries the deferral ----------------------


class _DeferringStore(_ScriptedStore):
    """Store double with a defer_cron_job method (Run 110)."""

    def __init__(self, script):
        super().__init__(script)
        self.defer_calls = []

    def defer_cron_job(self, job_id, next_run_at_ms):
        self.defer_calls.append((job_id, next_run_at_ms))
        return True


class TestSkippedEventCarriesDeferral(unittest.TestCase):
    """Run 110 — a deferred one-shot's skipped event names its new time."""

    def setUp(self):
        self._schedulers = []

    def tearDown(self):
        for sched in self._schedulers:
            try:
                sched.stop(timeout=2.0)
            except Exception:
                pass

    def _run_with_store(self, store, now):
        events = []
        done = threading.Event()

        def on_event(event, payload):
            events.append((event, payload))
            done.set()

        sched = PcCronScheduler(
            store,
            lambda j: None,
            poll_interval_sec=0.05,
            now_fn=lambda: now,
            on_event=on_event,
        )
        self._schedulers.append(sched)
        sched.start()
        done.wait(2.0)
        time.sleep(0.3)
        sched.stop(timeout=2.0)
        return events

    def test_once_skip_carries_deferred_to(self):
        store = _DeferringStore(
            [[_job(schedule_type="once", active_hours="08:00-22:00")]]
        )
        events = self._run_with_store(store, _dt(3, 0))
        self.assertEqual(len(events), 1)
        event, payload = events[0]
        self.assertEqual(event, CRON_JOB_SKIPPED)
        expected = int(_dt(8, 0).timestamp() * 1000)
        self.assertEqual(payload["deferredTo"], expected)
        self.assertEqual(store.defer_calls, [(1, expected)])
        self.assertNotIn("SECRET-INSTRUCTION-DO-NOT-LEAK", json.dumps(events))

    def test_once_skip_without_defer_method_has_no_deferred_to(self):
        # A pre-Run-110 store double has no defer_cron_job: the old
        # behaviour stands (skip recorded, no deferredTo in the event).
        store = _ScriptedStore(
            [[_job(schedule_type="once", active_hours="08:00-22:00")]]
        )
        events = self._run_with_store(store, _dt(3, 0))
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0][0], CRON_JOB_SKIPPED)
        self.assertNotIn("deferredTo", events[0][1])

    def test_retry_skip_never_defers(self):
        # A skipped retry is not deferred (Run 81 ladder wins) even
        # when the store could defer it.
        store = _DeferringStore(
            [[
                _job(
                    schedule_type="once",
                    active_hours="08:00-22:00",
                    is_retry=True,
                )
            ]]
        )
        events = self._run_with_store(store, _dt(3, 0))
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0][0], CRON_JOB_SKIPPED)
        self.assertNotIn("deferredTo", events[0][1])
        self.assertEqual(store.defer_calls, [])
        self.assertEqual(store.cleared, [1])


# --- bundled cron-logger hook ------------------------------------------


class TestBundledCronLogger(unittest.TestCase):
    def test_bundled_cron_logger_loads(self):
        reg = HookRegistry()
        reg.discover()
        names = [h["name"] for h in reg.list()]
        self.assertIn("cron-logger", names)
        self.assertNotIn("cron-logger", reg.errors)

    def test_cron_logger_writes_jsonl_without_title_text(self):
        with tempfile.TemporaryDirectory() as tmp:
            reg = HookRegistry(log_dir=tmp)
            reg.discover()
            self.assertIn("cron-logger", [h["name"] for h in reg.list()])
            res = reg.dispatch(
                CRON_JOB_SKIPPED,
                {
                    "jobId": 7,
                    "title": "Call mum about the trip",
                    "scheduleType": "daily",
                    "isRetry": False,
                    "reason": "outside_active_hours",
                    "activeHours": "08:00-22:00",
                },
            )
            self.assertEqual(res["handled"], 1)
            lines = (Path(tmp) / "hooks.jsonl").read_text(
                encoding="utf-8"
            ).strip().splitlines()
            self.assertEqual(len(lines), 1)
            entry = json.loads(lines[0])
            self.assertEqual(entry["event"], CRON_JOB_SKIPPED)
            self.assertEqual(entry["jobId"], 7)
            self.assertEqual(entry["reason"], "outside_active_hours")
            self.assertEqual(entry["activeHours"], "08:00-22:00")
            self.assertEqual(entry["titleLength"], len("Call mum about the trip"))
            blob = json.dumps(entry)
            self.assertNotIn("Call mum about the trip", blob)

    def test_cron_logger_records_deferred_to(self):
        # Run 110: a deferred one-shot's skipped line names its new
        # run time, so the log says when it will fire.
        with tempfile.TemporaryDirectory() as tmp:
            reg = HookRegistry(log_dir=tmp)
            reg.discover()
            res = reg.dispatch(
                CRON_JOB_SKIPPED,
                {
                    "jobId": 7,
                    "title": "Call mum about the trip",
                    "scheduleType": "once",
                    "isRetry": False,
                    "reason": "outside_active_hours",
                    "activeHours": "08:00-22:00",
                    "deferredTo": 1790000000000,
                },
            )
            self.assertEqual(res["handled"], 1)
            lines = (Path(tmp) / "hooks.jsonl").read_text(
                encoding="utf-8"
            ).strip().splitlines()
            self.assertEqual(len(lines), 1)
            entry = json.loads(lines[0])
            self.assertEqual(entry["deferredTo"], 1790000000000)


if __name__ == "__main__":
    unittest.main()
