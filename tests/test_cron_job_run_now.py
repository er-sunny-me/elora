"""Tests for Run 89 — cron job manual run (OpenClaw cron.run).

Covers the store's single-job fetch + pre-fire consume, and the
scheduler's run_job_now: preflight refusals, the shared fire path
(same trigger / retry / events as a scheduled fire), the in-flight
guard (manual vs poll, both directions), and the bundled cron-logger
line for a manual fire.
"""

import json
import os
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.intelligence.hooks import HookRegistry  # noqa: E402
from src.memory.cron_events import (  # noqa: E402
    CRON_JOB_FAILED,
    CRON_JOB_RETRY,
    CRON_JOB_SKIPPED,
    CRON_JOB_TRIGGERED,
)
from src.memory.cron_retry import OUTCOME_FAILED, OUTCOME_RETRY_SCHEDULED  # noqa: E402
from src.memory.cron_scheduler import (  # noqa: E402
    SKIPPED_ALREADY_RUNNING,
    PcCronScheduler,
)
from src.memory.memory_store import MemoryVectorStore  # noqa: E402

PAST_ONCE = "2020-01-01 00:00"


def _dt(hour, minute=0):
    return datetime(2026, 12, 7, hour, minute)


def _wait(event, timeout=5.0):
    return event.wait(timeout)


def _last_outcome(store, job_id):
    with store._connect() as conn:
        row = conn.execute(
            "SELECT outcome FROM cron_runs WHERE job_id = ? ORDER BY id DESC LIMIT 1",
            (job_id,),
        ).fetchone()
    return row[0] if row else None


def _outcomes(store, job_id):
    with store._connect() as conn:
        rows = conn.execute(
            "SELECT outcome FROM cron_runs WHERE job_id = ? ORDER BY id",
            (job_id,),
        ).fetchall()
    return [r[0] for r in rows]


class TestManualRunStore(unittest.TestCase):
    def _store(self, tmp):
        return MemoryVectorStore(os.path.join(tmp, "db"))

    def test_get_cron_job_found_and_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = self._store(tmp)
            res = store.create_cron_job("Call mum", "call her", "once", PAST_ONCE)
            job = store.get_cron_job(res["id"])
            self.assertEqual(job["id"], res["id"])
            self.assertEqual(job["title"], "Call mum")
            self.assertEqual(job["instruction"], "call her")
            self.assertEqual(job["schedule_type"], "once")
            self.assertTrue(job["enabled"])
            self.assertIn("nextRunFormatted", job)
            self.assertIsNone(store.get_cron_job(99999))

    def test_mark_fired_consumes_once_keeps_recurring(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = self._store(tmp)
            once = store.create_cron_job("Once", "do it", "once", PAST_ONCE)
            daily = store.create_cron_job("Daily", "do it", "daily", "23:59")
            self.assertTrue(store.mark_cron_job_fired(once["id"]))
            self.assertTrue(store.mark_cron_job_fired(daily["id"]))
            self.assertFalse(store.mark_cron_job_fired(99999))
            once_row = store.get_cron_job(once["id"])
            daily_row = store.get_cron_job(daily["id"])
            self.assertFalse(once_row["enabled"])
            self.assertTrue(daily_row["enabled"])
            self.assertIsNotNone(once_row["last_run_at"])
            self.assertIsNotNone(daily_row["last_run_at"])
            self.assertGreaterEqual(once_row["last_run_at"], once["nextRunAt"])


class TestManualRunScheduler(unittest.TestCase):
    def setUp(self):
        self._schedulers = []

    def tearDown(self):
        for sched in self._schedulers:
            try:
                sched.stop(timeout=2.0)
            except Exception:
                pass

    def _store(self, tmp):
        return MemoryVectorStore(os.path.join(tmp, "db"))

    def _sched(self, store, on_trigger, events=None, alerts=None, now=None):
        sched = PcCronScheduler(
            store,
            on_trigger,
            poll_interval_sec=0.05,
            now_fn=lambda: now or datetime.now(),
            on_permanent_failure=(
                (lambda j, c, a: alerts.append((j["id"], c, a)))
                if alerts is not None
                else None
            ),
            on_event=(
                (lambda e, p: events.append((e, p)))
                if events is not None
                else None
            ),
        )
        self._schedulers.append(sched)
        return sched

    def _past_once(self, store, title="Once job"):
        return store.create_cron_job(title, "do it", "once", PAST_ONCE)

    def _due_daily(self, store, title="Daily job"):
        # Daily 23:59 is never top-of-hour, so no stagger moves it;
        # push next_run_at into the past so the poll sees it as due.
        res = store.create_cron_job(title, "do it", "daily", "23:59")
        with store._connect() as conn:
            conn.execute(
                "UPDATE cron_jobs SET next_run_at = ? WHERE id = ?",
                (int(time.time() * 1000) - 1000, res["id"]),
            )
        return res

    # --- preflight ----------------------------------------------------

    def test_missing_job_returns_not_found_without_firing(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = self._store(tmp)
            fired = []
            sched = self._sched(store, lambda j: fired.append(j))
            res = sched.run_job_now(99999)
            self.assertEqual(
                res, {"ok": False, "ran": False, "reason": "not_found", "jobId": 99999}
            )
            self.assertEqual(fired, [])

    def test_bad_id_returns_not_found(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = self._store(tmp)
            sched = self._sched(store, lambda j: None)
            self.assertEqual(
                sched.run_job_now("abc")["reason"], "not_found"
            )
            self.assertEqual(
                sched.run_job_now(None)["reason"], "not_found"
            )

    def test_disabled_job_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = self._store(tmp)
            res = self._past_once(store)
            store.toggle_cron_job(res["id"], False)
            fired = []
            sched = self._sched(store, lambda j: fired.append(j))
            got = sched.run_job_now(res["id"])
            self.assertEqual(
                got, {"ok": True, "ran": False, "reason": "disabled", "jobId": res["id"]}
            )
            self.assertEqual(fired, [])
            self.assertFalse(store.get_cron_job(res["id"])["enabled"])

    # --- the fire itself ----------------------------------------------

    def test_recurring_manual_run_fires_and_keeps_schedule(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = self._store(tmp)
            res = self._due_daily(store)
            before = store.get_cron_job(res["id"])
            fired = []
            events = []
            sched = self._sched(store, lambda j: fired.append(j), events=events)
            got = sched.run_job_now(res["id"])
            self.assertEqual(got, {"ok": True, "ran": True, "jobId": res["id"]})
            self.assertEqual(len(fired), 1)
            self.assertTrue(fired[0].get("manual_run"))
            # The manual run is an extra occurrence: next_run_at is
            # untouched, the job stays enabled, last_run_at is stamped.
            after = store.get_cron_job(res["id"])
            self.assertEqual(after["next_run_at"], before["next_run_at"])
            self.assertTrue(after["enabled"])
            self.assertIsNotNone(after["last_run_at"])
            # The triggered event is tagged so a hook can tell a
            # test-fire from a scheduled one; no instruction text.
            self.assertEqual(len(events), 1)
            event, payload = events[0]
            self.assertEqual(event, CRON_JOB_TRIGGERED)
            self.assertEqual(
                payload,
                {"jobId": res["id"], "title": "Daily job", "scheduleType": "daily",
                 "isRetry": False, "manual": True},
            )
            self.assertNotIn("do it", json.dumps(events))

    def test_once_manual_run_is_consumed(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = self._store(tmp)
            res = self._past_once(store)
            fired = []
            sched = self._sched(store, lambda j: fired.append(j))
            got = sched.run_job_now(res["id"])
            self.assertEqual(got, {"ok": True, "ran": True, "jobId": res["id"]})
            self.assertEqual(len(fired), 1)
            after = store.get_cron_job(res["id"])
            self.assertFalse(after["enabled"])
            # A spent one-shot never fires again on the next poll.
            self.assertEqual(store.poll_due_jobs(), [])

    def test_manual_run_bypasses_active_hours(self):
        # 03:00 is outside 08:00-22:00, so the poll would skip this
        # job — but a manual run is the owner asking for *now*.
        with tempfile.TemporaryDirectory() as tmp:
            store = self._store(tmp)
            res = store.create_cron_job(
                "Night job", "do it", "daily", "10:00",
                active_hours="08:00-22:00",
            )
            with store._connect() as conn:
                conn.execute(
                    "UPDATE cron_jobs SET next_run_at = ? WHERE id = ?",
                    (int(time.time() * 1000) - 1000, res["id"]),
                )
            fired = []
            sched = self._sched(
                store, lambda j: fired.append(j), now=_dt(3, 0)
            )
            got = sched.run_job_now(res["id"])
            self.assertEqual(got, {"ok": True, "ran": True, "jobId": res["id"]})
            self.assertEqual(len(fired), 1)

    def test_scheduled_fire_payload_has_no_manual_flag(self):
        # Regression pin: a scheduled fire's triggered payload is
        # exactly what it was before Run 89 — no "manual" key.
        with tempfile.TemporaryDirectory() as tmp:
            store = self._store(tmp)
            self._due_daily(store)
            events = []
            done = threading.Event()

            def on_event(event, payload):
                events.append((event, payload))
                done.set()

            sched = self._sched(store, lambda j: None, events=None)
            sched.on_event = on_event
            sched.start()
            self.assertTrue(_wait(done))
            time.sleep(0.2)
            sched.stop(timeout=2.0)
            self.assertEqual(len(events), 1)
            self.assertEqual(events[0][0], CRON_JOB_TRIGGERED)
            self.assertEqual(
                set(events[0][1]),
                {"jobId", "title", "scheduleType", "isRetry"},
            )

    # --- failure handling (same path as a scheduled fire) --------------

    def test_transient_failure_schedules_retry(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = self._store(tmp)
            res = self._due_daily(store)
            events = []
            alerts = []

            def boom(job):
                raise RuntimeError("RateLimitError: 429 Too Many Requests")

            sched = self._sched(store, boom, events=events, alerts=alerts)
            got = sched.run_job_now(res["id"])
            self.assertEqual(got["ok"], False)
            self.assertEqual(got["ran"], True)
            self.assertEqual(got["reason"], "rate_limit")
            self.assertEqual(got["jobId"], res["id"])
            self.assertEqual(_last_outcome(store, res["id"]), OUTCOME_RETRY_SCHEDULED)
            row = store.get_cron_job(res["id"])
            self.assertEqual(row["retry_count"], 1)
            self.assertIsNotNone(row["retry_at"])
            self.assertEqual(len(events), 1)
            self.assertEqual(events[0][0], CRON_JOB_RETRY)
            self.assertEqual(events[0][1]["category"], "rate_limit")
            self.assertEqual(alerts, [])

    def test_permanent_failure_records_and_disables_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = self._store(tmp)
            res = self._past_once(store)
            events = []
            alerts = []

            def boom(job):
                raise ValueError("bad input, will never work")

            sched = self._sched(store, boom, events=events, alerts=alerts)
            got = sched.run_job_now(res["id"])
            self.assertEqual(got["ok"], False)
            self.assertEqual(got["ran"], True)
            self.assertEqual(got["reason"], "failed")
            self.assertEqual(_last_outcome(store, res["id"]), OUTCOME_FAILED)
            self.assertFalse(store.get_cron_job(res["id"])["enabled"])
            self.assertEqual(len(events), 1)
            self.assertEqual(events[0][0], CRON_JOB_FAILED)
            self.assertEqual(len(alerts), 1)
            self.assertEqual(alerts[0][0], res["id"])
            self.assertIsNone(alerts[0][1])

    def test_manual_run_clears_pending_retry_on_success(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = self._store(tmp)
            res = self._due_daily(store)
            store.schedule_retry(res["id"], 60_000)
            row = store.get_cron_job(res["id"])
            self.assertEqual(row["retry_count"], 1)
            self.assertIsNotNone(row["retry_at"])
            sched = self._sched(store, lambda j: None)
            got = sched.run_job_now(res["id"])
            self.assertTrue(got["ran"])
            row = store.get_cron_job(res["id"])
            self.assertEqual(row["retry_count"], 0)
            self.assertIsNone(row["retry_at"])

    def test_manual_run_of_once_that_fails_transiently_retries(self):
        # A one-shot consumed by the manual run is re-enabled by the
        # retry (schedule_retry's rule), exactly like a polled failure.
        with tempfile.TemporaryDirectory() as tmp:
            store = self._store(tmp)
            res = self._past_once(store)

            def boom(job):
                raise RuntimeError("fetch failed")

            sched = self._sched(store, boom)
            got = sched.run_job_now(res["id"])
            self.assertFalse(got["ok"])
            self.assertEqual(got["reason"], "network")
            self.assertEqual(_last_outcome(store, res["id"]), OUTCOME_RETRY_SCHEDULED)
            self.assertTrue(store.get_cron_job(res["id"])["enabled"])

    # --- in-flight guard ----------------------------------------------

    def test_second_manual_run_waits_for_first_then_fires(self):
        # Run 104: the second synchronous run no longer dies as
        # already-running — it waits for the slot, then fires, so two
        # back-to-back "run now" calls serialize instead of one
        # refusing.
        with tempfile.TemporaryDirectory() as tmp:
            store = self._store(tmp)
            res = self._due_daily(store)
            entered = threading.Event()
            release = threading.Event()
            calls = []

            def blocking(job):
                calls.append(job["id"])
                if len(calls) == 1:
                    entered.set()
                    self.assertTrue(release.wait(5.0))

            sched = self._sched(store, blocking)
            first = threading.Thread(
                target=lambda: setattr(
                    self, "_first_res", sched.run_job_now(res["id"])
                )
            )
            first.start()
            self.assertTrue(_wait(entered))
            second = threading.Thread(
                target=lambda: setattr(
                    self, "_second_res", sched.run_job_now(res["id"])
                )
            )
            second.start()
            # The second run is still waiting — no refusal, no fire yet.
            time.sleep(0.3)
            self.assertTrue(second.is_alive())
            self.assertEqual(calls, [res["id"]])
            release.set()
            first.join(timeout=5.0)
            second.join(timeout=5.0)
            self.assertFalse(first.is_alive())
            self.assertFalse(second.is_alive())
            self.assertEqual(getattr(self, "_first_res"), {"ok": True, "ran": True, "jobId": res["id"]})
            self.assertEqual(getattr(self, "_second_res"), {"ok": True, "ran": True, "jobId": res["id"]})
            self.assertEqual(calls, [res["id"], res["id"]])

    def test_second_sync_run_of_once_job_is_not_a_double_fire(self):
        # Run 104: two synchronous runs of a one-shot — the first
        # consumes it, the second is refused as disabled (by the
        # first check, or by the re-validation after the wait if it
        # read the job before the first run consumed it) — either
        # way the same occurrence never fires twice.
        with tempfile.TemporaryDirectory() as tmp:
            store = self._store(tmp)
            res = self._past_once(store)
            entered = threading.Event()
            release = threading.Event()
            calls = []

            def blocking(job):
                calls.append(job["id"])
                entered.set()
                self.assertTrue(release.wait(5.0))

            sched = self._sched(store, blocking)
            first = threading.Thread(
                target=lambda: setattr(
                    self, "_first_res", sched.run_job_now(res["id"])
                )
            )
            first.start()
            self.assertTrue(_wait(entered))
            second = threading.Thread(
                target=lambda: setattr(
                    self, "_second_res", sched.run_job_now(res["id"])
                )
            )
            second.start()
            release.set()
            first.join(timeout=5.0)
            second.join(timeout=5.0)
            self.assertFalse(first.is_alive())
            self.assertFalse(second.is_alive())
            self.assertEqual(getattr(self, "_first_res"), {"ok": True, "ran": True, "jobId": res["id"]})
            self.assertEqual(
                getattr(self, "_second_res"),
                {"ok": True, "ran": False, "reason": "disabled",
                 "jobId": res["id"]},
            )
            self.assertEqual(calls, [res["id"]])

    def test_poll_fire_then_sync_manual_run_fires_after(self):
        # Run 104: the poll fires first; the synchronous manual run
        # waits for the slot instead of being refused, then fires.
        with tempfile.TemporaryDirectory() as tmp:
            store = self._store(tmp)
            res = self._due_daily(store)
            entered = threading.Event()
            release = threading.Event()
            calls = []

            def blocking(job):
                calls.append(job["id"])
                if len(calls) == 1:
                    entered.set()
                    self.assertTrue(release.wait(5.0))

            sched = self._sched(store, blocking)
            sched.start()
            self.assertTrue(_wait(entered))
            manual = threading.Thread(
                target=lambda: setattr(
                    self, "_manual_res", sched.run_job_now(res["id"])
                )
            )
            manual.start()
            # Still waiting — the poll fire is the only call so far.
            time.sleep(0.3)
            self.assertTrue(manual.is_alive())
            self.assertEqual(calls, [res["id"]])
            release.set()
            manual.join(timeout=5.0)
            self.assertFalse(manual.is_alive())
            self.assertEqual(getattr(self, "_manual_res"), {"ok": True, "ran": True, "jobId": res["id"]})
            sched.stop(timeout=2.0)
            self.assertEqual(calls, [res["id"], res["id"]])

    def test_manual_run_blocks_poll_fire(self):
        # The manual run holds the slot; the poll occurrence is skipped
        # (visible to hooks), and the job fires exactly once.
        with tempfile.TemporaryDirectory() as tmp:
            store = self._store(tmp)
            res = self._due_daily(store)
            entered = threading.Event()
            release = threading.Event()
            calls = []
            events = []

            def blocking(job):
                calls.append(job["id"])
                entered.set()
                self.assertTrue(release.wait(5.0))

            sched = self._sched(store, blocking, events=events)
            first = threading.Thread(
                target=lambda: setattr(
                    self, "_first_res", sched.run_job_now(res["id"])
                )
            )
            first.start()
            self.assertTrue(_wait(entered))
            sched.start()
            deadline = time.time() + 3.0
            while time.time() < deadline:
                if any(e == CRON_JOB_SKIPPED for e, _ in events):
                    break
                time.sleep(0.05)
            skipped = [p for e, p in events if e == CRON_JOB_SKIPPED]
            self.assertEqual(len(skipped), 1)
            self.assertEqual(skipped[0]["reason"], "already_running")
            self.assertEqual(skipped[0]["jobId"], res["id"])
            # A recurring skip leaves no cron_runs row (unchanged).
            self.assertEqual(_outcomes(store, res["id"]), [])
            release.set()
            first.join(timeout=5.0)
            sched.stop(timeout=2.0)
            time.sleep(0.3)
            self.assertEqual(getattr(self, "_first_res"), {"ok": True, "ran": True, "jobId": res["id"]})
            self.assertEqual(calls, [res["id"]])
            # The manual triggered event carries the flag; the skip does not.
            triggered = [p for e, p in events if e == CRON_JOB_TRIGGERED]
            self.assertEqual(len(triggered), 1)
            self.assertTrue(triggered[0].get("manual"))

    def test_poll_skip_of_once_is_recorded_when_manual_holds_mark(self):
        # White-box: the poll's _fire_job on a one-shot while a manual
        # run holds the slot — the occurrence is recorded, because the
        # poll already consumed the one-shot and it would otherwise
        # vanish without a trace.
        with tempfile.TemporaryDirectory() as tmp:
            store = self._store(tmp)
            res = self._past_once(store)
            entered = threading.Event()
            release = threading.Event()
            events = []

            def blocking(job):
                entered.set()
                self.assertTrue(release.wait(5.0))

            sched = self._sched(store, blocking, events=events)
            first = threading.Thread(
                target=lambda: sched.run_job_now(res["id"])
            )
            first.start()
            self.assertTrue(_wait(entered))
            job_row = store.get_cron_job(res["id"])
            got = sched._fire_job(dict(job_row), manual=False)
            self.assertEqual(got["reason"], "already-running")
            self.assertFalse(got["ran"])
            skipped = [p for e, p in events if e == CRON_JOB_SKIPPED]
            self.assertEqual(len(skipped), 1)
            self.assertEqual(skipped[0]["reason"], "already_running")
            self.assertEqual(
                _outcomes(store, res["id"]), [SKIPPED_ALREADY_RUNNING]
            )
            release.set()
            first.join(timeout=5.0)
            sched.stop(timeout=2.0)


class TestBundledCronLoggerManual(unittest.TestCase):
    def test_manual_triggered_line_carries_manual_true(self):
        with tempfile.TemporaryDirectory() as tmp:
            reg = HookRegistry(log_dir=tmp)
            reg.discover()
            self.assertIn("cron-logger", [h["name"] for h in reg.list()])
            res = reg.dispatch(
                CRON_JOB_TRIGGERED,
                {
                    "jobId": 7,
                    "title": "Call mum about the trip",
                    "scheduleType": "daily",
                    "isRetry": False,
                    "manual": True,
                },
            )
            self.assertEqual(res["handled"], 1)
            lines = (Path(tmp) / "hooks.jsonl").read_text(
                encoding="utf-8"
            ).strip().splitlines()
            self.assertEqual(len(lines), 1)
            entry = json.loads(lines[0])
            self.assertEqual(entry["event"], CRON_JOB_TRIGGERED)
            self.assertTrue(entry["manual"])
            self.assertEqual(entry["titleLength"], len("Call mum about the trip"))
            self.assertNotIn("Call mum about the trip", json.dumps(entry))

    def test_scheduled_triggered_line_has_no_manual_key(self):
        with tempfile.TemporaryDirectory() as tmp:
            reg = HookRegistry(log_dir=tmp)
            reg.discover()
            reg.dispatch(
                CRON_JOB_TRIGGERED,
                {
                    "jobId": 7,
                    "title": "Call mum",
                    "scheduleType": "daily",
                    "isRetry": False,
                },
            )
            entry = json.loads(
                (Path(tmp) / "hooks.jsonl").read_text(encoding="utf-8").strip()
            )
            self.assertNotIn("manual", entry)


if __name__ == "__main__":
    unittest.main()
