"""Tests for Run 81 — cron trigger-failure retry (OpenClaw retry-hint)
— plus Run 83 deterministic retry stagger (OpenClaw stagger.ts).

Covers the pure classifier + backoff, the store's durable retry state
(migration, schedule/clear, poll behaviour), and the scheduler's
retry-vs-final decision including the owner alert.
"""

import os
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.memory.cron_retry import (  # noqa: E402
    MAX_RETRIES,
    OUTCOME_FAILED,
    OUTCOME_RETRY_SCHEDULED,
    classify_trigger_failure,
    retry_delay_sec,
)
from src.memory.cron_scheduler import PcCronScheduler  # noqa: E402
from src.memory.memory_store import MemoryVectorStore  # noqa: E402

PAST_ONCE = "2020-01-01 00:00"


def _dt(hour, minute=0):
    return datetime(2026, 12, 7, hour, minute)


# --- classifier -------------------------------------------------------


class TestClassifyTriggerFailure(unittest.TestCase):
    def _retryable(self, error):
        hint = classify_trigger_failure(error)
        self.assertTrue(hint["retryable"], f"{error!r} should be retryable: {hint}")
        return hint["category"]

    def _permanent(self, error):
        hint = classify_trigger_failure(error)
        self.assertFalse(hint["retryable"], f"{error!r} should be permanent: {hint}")
        self.assertIsNone(hint["category"])

    def test_rate_limit(self):
        self.assertEqual(self._retryable("rate limit exceeded"), "rate_limit")
        self.assertEqual(self._retryable("RateLimitError: 429 Too Many Requests"), "rate_limit")
        self.assertEqual(self._retryable("HTTP 429"), "rate_limit")
        self.assertEqual(self._retryable("429"), "rate_limit")
        self.assertEqual(self._retryable("quota exceeded for today"), "rate_limit")
        self.assertEqual(self._retryable("API error 429"), "rate_limit")

    def test_overloaded(self):
        self.assertEqual(self._retryable("model overloaded, try again"), "overloaded")
        self.assertEqual(self._retryable("capacity exceeded"), "overloaded")
        self.assertEqual(self._retryable("529"), "overloaded")
        self.assertEqual(self._retryable("server is busy"), "overloaded")

    def test_network(self):
        self.assertEqual(self._retryable("ConnectionResetError: [Errno 104] Connection reset by peer"), "network")
        self.assertEqual(self._retryable("fetch failed"), "network")
        self.assertEqual(self._retryable("ECONNREFUSED while dialing"), "network")
        self.assertEqual(self._retryable("ConnectionError: HTTPSConnectionPool host down"), "network")
        self.assertEqual(self._retryable("temporary failure in name resolution"), "network")

    def test_timeout(self):
        self.assertEqual(self._retryable(TimeoutError("timed out")), "timeout")
        self.assertEqual(self._retryable(TimeoutError()), "timeout")
        self.assertEqual(self._retryable("operation timeout after 30s"), "timeout")

    def test_server_error(self):
        self.assertEqual(self._retryable("500 Internal Server Error"), "server_error")
        self.assertEqual(self._retryable("HTTP 502 Bad Gateway"), "server_error")
        self.assertEqual(self._retryable("503"), "server_error")
        self.assertEqual(self._retryable("Service Unavailable, try later"), "server_error")
        self.assertEqual(self._retryable("status code 500"), "server_error")

    def test_bare_5xx_numbers_are_not_server_errors(self):
        # OpenClaw's hard-won lesson: incidental numbers in prose must not
        # mark a permanent failure retryable.
        self._permanent("exited with 503 lines")
        self._permanent("context limit 512 exceeded")
        self._permanent("pid 511 killed")
        self._permanent("429 requests served today")
        self._permanent("processed 500 records, 3 failed")

    def test_permanent(self):
        self._permanent("invalid input: bad schedule value")
        self._permanent(ValueError("boom"))
        self._permanent("billing error: card declined")
        self._permanent("job not found")
        self._permanent("")
        self._permanent("   ")
        self._permanent(None)

    def test_first_matching_category_wins(self):
        # Rate limit beats server error when both appear.
        self.assertEqual(
            self._retryable("rate limit exceeded (upstream 500)"), "rate_limit"
        )


class TestRetryDelaySec(unittest.TestCase):
    def test_ladder(self):
        self.assertEqual(retry_delay_sec(1), 30)
        self.assertEqual(retry_delay_sec(2), 60)
        self.assertEqual(retry_delay_sec(3), 120)
        self.assertEqual(retry_delay_sec(4), 240)

    def test_cap(self):
        self.assertEqual(retry_delay_sec(10), 900)
        self.assertEqual(retry_delay_sec(100), 900)

    def test_bad_attempt_means_first_retry(self):
        self.assertEqual(retry_delay_sec(0), 30)
        self.assertEqual(retry_delay_sec(-2), 30)
        self.assertEqual(retry_delay_sec("nope"), 30)
        self.assertEqual(retry_delay_sec(None), 30)

    def test_custom_base_and_cap(self):
        self.assertEqual(retry_delay_sec(2, base_sec=10, max_sec=15), 15)
        self.assertEqual(retry_delay_sec(1, base_sec=10, max_sec=15), 10)


class TestRetryStagger(unittest.TestCase):
    """Run 83 — deterministic per-job stagger (OpenClaw stagger.ts)."""

    def test_no_job_id_is_exact_ladder(self):
        # Back-compatible: callers without a job id get the old numbers.
        self.assertEqual(retry_delay_sec(1, job_id=None), 30)
        self.assertEqual(retry_delay_sec(3, job_id=None), 120)

    def test_deterministic_per_job_and_attempt(self):
        for job_id in (1, 8, "reminder-42"):
            for attempt in (1, 2, 3):
                first = retry_delay_sec(attempt, job_id=job_id)
                self.assertEqual(
                    retry_delay_sec(attempt, job_id=job_id), first,
                    f"job {job_id!r} attempt {attempt} must be stable",
                )

    def test_stays_within_quarter_of_ladder(self):
        for attempt, ladder in ((1, 30), (2, 60), (3, 120), (4, 240)):
            for job_id in range(1, 21):
                delay = retry_delay_sec(attempt, job_id=job_id)
                self.assertGreaterEqual(delay, int(ladder * 0.75))
                self.assertLessEqual(delay, int(ladder * 1.25) + 1)

    def test_different_jobs_spread(self):
        # Twenty jobs failing on the same attempt must not all retry at
        # the same second — that is the whole point of the stagger.
        delays = {retry_delay_sec(1, job_id=i) for i in range(1, 21)}
        self.assertGreaterEqual(len(delays), 5)

    def test_same_job_differs_across_attempts(self):
        delays = {retry_delay_sec(a, job_id=7) for a in (1, 2, 3)}
        self.assertEqual(len(delays), 3)

    def test_cap_still_holds_with_stagger(self):
        for job_id in range(1, 21):
            self.assertLessEqual(retry_delay_sec(10, job_id=job_id), 900)
            self.assertGreaterEqual(retry_delay_sec(10, job_id=job_id), 1)

    def test_zero_jitter_is_exact_ladder(self):
        for job_id in (1, 2, 3):
            self.assertEqual(retry_delay_sec(2, job_id=job_id, jitter_frac=0), 60)

    def test_bad_jitter_frac_falls_back_safely(self):
        for bad in (None, "nope", -1, 5):
            delay = retry_delay_sec(1, job_id=3, jitter_frac=bad)
            self.assertGreaterEqual(delay, 15)  # never below half the ladder
            self.assertLessEqual(delay, 45)  # never above 1.5x the ladder

    def test_bad_attempt_with_job_id_still_first_retry(self):
        delay = retry_delay_sec(0, job_id=9)
        self.assertGreaterEqual(delay, 22)
        self.assertLessEqual(delay, 38)

    def test_string_and_int_ids_both_work(self):
        self.assertIsInstance(retry_delay_sec(1, job_id="abc"), int)
        self.assertIsInstance(retry_delay_sec(1, job_id=123), int)


# --- store ------------------------------------------------------------


class TestStoreRetry(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.store = MemoryVectorStore(os.path.join(self._tmp.name, "db"))

    def tearDown(self):
        self._tmp.cleanup()

    def _past_once(self, title="Once"):
        return self.store.create_cron_job(title, "do it", "once", PAST_ONCE)

    def test_new_job_has_no_retry_state(self):
        self._past_once()
        job = self.store.list_cron_jobs()[0]
        self.assertEqual(job["retry_count"], 0)
        self.assertIsNone(job["retry_at"])

    def test_legacy_db_gains_retry_columns(self):
        # A pre-Run-81 database has active_hours but no retry columns.
        legacy_path = os.path.join(self._tmp.name, "legacy.db")
        conn = sqlite3.connect(legacy_path)
        conn.execute(
            """CREATE TABLE cron_jobs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                title TEXT NOT NULL, instruction TEXT NOT NULL,
                schedule_type TEXT NOT NULL, schedule_value TEXT NOT NULL,
                next_run_at INTEGER NOT NULL, last_run_at INTEGER,
                enabled INTEGER NOT NULL DEFAULT 1,
                auto_execute INTEGER NOT NULL DEFAULT 0,
                action_type TEXT NOT NULL DEFAULT 'agent',
                action_target TEXT NOT NULL DEFAULT '',
                active_hours TEXT,
                created_at INTEGER NOT NULL)"""
        )
        conn.execute(
            """CREATE TABLE cron_runs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                job_id INTEGER NOT NULL, started_at INTEGER NOT NULL,
                outcome TEXT NOT NULL)"""
        )
        conn.execute(
            "INSERT INTO cron_jobs (title, instruction, schedule_type,"
            " schedule_value, next_run_at, created_at)"
            " VALUES ('Old', 'x', 'daily', '09:00', 9999999999999, 1)"
        )
        conn.commit()
        conn.close()
        legacy = MemoryVectorStore(legacy_path)
        jobs = legacy.list_cron_jobs()
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0]["retry_count"], 0)
        self.assertIsNone(jobs[0]["retry_at"])
        # ...and retries work on the migrated row.
        self.assertEqual(legacy.schedule_retry(jobs[0]["id"], 1000), 1)

    def test_schedule_retry_reenables_once_job(self):
        res = self._past_once()
        jid = res["id"]
        now = int(time.time() * 1000)
        # First poll fires (and disables) the once job.
        due = self.store.poll_due_jobs(now)
        self.assertEqual([j["id"] for j in due], [jid])
        self.assertFalse(self.store.list_cron_jobs()[0]["enabled"])
        # Scheduling a retry re-enables it with a due time in the future.
        count = self.store.schedule_retry(jid, 30_000, now_ms=now)
        self.assertEqual(count, 1)
        job = self.store.list_cron_jobs()[0]
        self.assertTrue(job["enabled"])
        self.assertEqual(job["retry_count"], 1)
        self.assertEqual(job["retry_at"], now + 30_000)
        # Not due yet.
        self.assertEqual(self.store.poll_due_jobs(now + 29_000), [])
        # Due at the retry time: returned as a retry, next_run_at untouched,
        # and the retry slot is consumed (a second poll finds nothing).
        due = self.store.poll_due_jobs(now + 30_000)
        self.assertEqual(len(due), 1)
        self.assertTrue(due[0]["is_retry"])
        self.assertEqual(due[0]["next_run_at"], job["next_run_at"])
        self.assertEqual(self.store.poll_due_jobs(now + 30_000), [])
        # A successful retry leaves the once job disabled again.
        self.assertFalse(self.store.list_cron_jobs()[0]["enabled"])

    def test_retry_does_not_advance_recurring_next_run(self):
        res = self.store.create_cron_job("Daily", "x", "daily", "09:00")
        jid = res["id"]
        now = int(time.time() * 1000)
        # Force it due by moving next_run_at into the past.
        with self.store._connect() as conn:
            conn.execute(
                "UPDATE cron_jobs SET next_run_at = ? WHERE id = ?",
                (now - 1000, jid),
            )
        due = self.store.poll_due_jobs(now)
        self.assertEqual(len(due), 1)
        next_run = self.store.list_cron_jobs()[0]["next_run_at"]
        self.assertGreater(next_run, now)
        self.store.schedule_retry(jid, 5000, now_ms=now)
        due = self.store.poll_due_jobs(now + 5000)
        self.assertEqual(len(due), 1)
        self.assertTrue(due[0]["is_retry"])
        # The recurring schedule was not advanced by the retry poll.
        self.assertEqual(self.store.list_cron_jobs()[0]["next_run_at"], next_run)

    def test_fresh_occurrence_subsumes_pending_retry(self):
        res = self.store.create_cron_job("Fast", "x", "interval", "5m")
        jid = res["id"]
        now = int(time.time() * 1000)
        with self.store._connect() as conn:
            conn.execute(
                "UPDATE cron_jobs SET next_run_at = ? WHERE id = ?",
                (now - 1000, jid),
            )
        self.assertEqual(len(self.store.poll_due_jobs(now)), 1)
        # Fail it: a retry is pending 30s out, but the next occurrence is
        # only 5 minutes away.
        self.store.schedule_retry(jid, 30_000, now_ms=now)
        # While the retry is pending, the job stays hidden even though its
        # next_run_at is in the past relative to later polls... (the next
        # occurrence is now+5m, so nothing is due yet anyway).
        self.assertEqual(self.store.poll_due_jobs(now + 10_000), [])
        # At the next occurrence the retry is subsumed: a fresh occurrence
        # fires instead of the stale retry, and the retry state is cleared.
        due = self.store.poll_due_jobs(now + 300_000)
        self.assertEqual(len(due), 1)
        self.assertNotIn("is_retry", due[0])
        self.assertEqual(due[0]["retry_count"], 0)
        self.assertIsNone(due[0]["retry_at"])
        job = self.store.list_cron_jobs()[0]
        self.assertEqual(job["retry_count"], 0)
        self.assertIsNone(job["retry_at"])

    def test_clear_retry_resets(self):
        res = self._past_once()
        jid = res["id"]
        now = int(time.time() * 1000)
        self.store.poll_due_jobs(now)
        self.store.schedule_retry(jid, 1000, now_ms=now)
        self.store.clear_retry(jid)
        job = self.store.list_cron_jobs()[0]
        self.assertEqual(job["retry_count"], 0)
        self.assertIsNone(job["retry_at"])

    def test_schedule_retry_missing_job_returns_none(self):
        self.assertIsNone(self.store.schedule_retry(424242, 1000))

    def test_disabled_job_retry_never_polled(self):
        res = self._past_once()
        jid = res["id"]
        now = int(time.time() * 1000)
        self.store.poll_due_jobs(now)
        self.store.schedule_retry(jid, 1000, now_ms=now)
        self.store.toggle_cron_job(jid, False)
        self.assertEqual(self.store.poll_due_jobs(now + 5000), [])


# --- scheduler --------------------------------------------------------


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


class _BareStore:
    """Old-style double: no retry methods at all (pre-Run-81 doubles)."""

    def __init__(self, script):
        self.script = list(script)

    def poll_due_jobs(self):
        if self.script:
            return [dict(j) for j in self.script.pop(0)]
        return []


class TestSchedulerRetry(unittest.TestCase):
    def setUp(self):
        self._schedulers = []

    def tearDown(self):
        for sched in self._schedulers:
            try:
                sched.stop(timeout=2.0)
            except Exception:
                pass

    def _run(self, jobs, on_trigger=None, now=None, alerts=None, store=None):
        fired = []
        event = threading.Event()
        if on_trigger is None:
            def on_trigger(job):
                fired.append(job)
                event.set()
        store = store if store is not None else _ScriptedStore([jobs])
        sched = PcCronScheduler(
            store, on_trigger, poll_interval_sec=0.05,
            now_fn=lambda: now or _dt(10, 0),
            on_permanent_failure=(
                (lambda j, c, a: alerts.append((j["id"], c, a)))
                if alerts is not None else None
            ),
        )
        self._schedulers.append(sched)
        sched.start()
        event.wait(1.5)
        time.sleep(0.3)
        sched.stop(timeout=2.0)
        return fired, store, sched

    def test_transient_failure_schedules_retry(self):
        alerts = []
        job = {"id": 1, "title": "Flaky", "schedule_type": "daily",
               "retry_count": 0, "active_hours": None}
        attempts = []

        def on_trigger(j):
            attempts.append(j["id"])
            raise RuntimeError("fetch failed")

        _, store, _ = self._run([job], on_trigger=on_trigger, alerts=alerts)
        self.assertEqual(attempts, [1])
        # Run 83: the delay is staggered per (job, attempt) — attempt 1
        # waits 30s +/- 25%, so pin the window, not the exact second.
        self.assertEqual(len(store.scheduled), 1)
        self.assertEqual(store.scheduled[0][0], 1)
        self.assertGreaterEqual(store.scheduled[0][1], 22_500)
        self.assertLessEqual(store.scheduled[0][1], 37_500)
        self.assertEqual(store.recorded, [(1, OUTCOME_RETRY_SCHEDULED)])
        self.assertEqual(alerts, [])

    def test_permanent_failure_records_failed_and_alerts(self):
        alerts = []
        job = {"id": 2, "title": "Broken", "schedule_type": "daily",
               "retry_count": 0, "active_hours": None}

        def on_trigger(j):
            raise ValueError("invalid input: bad schedule")

        _, store, _ = self._run([job], on_trigger=on_trigger, alerts=alerts)
        self.assertEqual(store.scheduled, [])
        self.assertEqual(store.recorded, [(2, OUTCOME_FAILED)])
        self.assertEqual(alerts, [(2, None, 1)])

    def test_retry_exhaustion_disables_once_job_and_alerts(self):
        alerts = []
        job = {"id": 3, "title": "Dead", "schedule_type": "once",
               "retry_count": MAX_RETRIES, "active_hours": None}

        def on_trigger(j):
            raise RuntimeError("HTTP 500 Internal Server Error")

        _, store, _ = self._run([job], on_trigger=on_trigger, alerts=alerts)
        self.assertEqual(store.scheduled, [])
        self.assertEqual(store.recorded, [(3, OUTCOME_FAILED)])
        self.assertEqual(store.toggled, [(3, False)])
        self.assertEqual(alerts, [(3, "server_error", MAX_RETRIES + 1)])

    def test_exhaustion_keeps_recurring_job_enabled(self):
        alerts = []
        job = {"id": 4, "title": "Flaky daily", "schedule_type": "daily",
               "retry_count": MAX_RETRIES, "active_hours": None}

        def on_trigger(j):
            raise ConnectionError("connection reset by peer")

        _, store, _ = self._run([job], on_trigger=on_trigger, alerts=alerts)
        self.assertEqual(store.recorded, [(4, OUTCOME_FAILED)])
        self.assertEqual(store.toggled, [])
        self.assertEqual(alerts, [(4, "network", MAX_RETRIES + 1)])

    def test_success_after_retry_clears_state(self):
        job = {"id": 5, "title": "Recovered", "schedule_type": "daily",
               "retry_count": 1, "is_retry": True, "active_hours": None}
        fired, store, _ = self._run([job])
        self.assertEqual([j["id"] for j in fired], [5])
        self.assertEqual(store.cleared, [5])
        self.assertEqual(store.recorded, [])

    def test_active_hours_skip_of_retry_clears_state(self):
        job = {"id": 6, "title": "Night retry", "schedule_type": "daily",
               "retry_count": 2, "is_retry": True,
               "active_hours": "08:00-22:00"}
        fired, store, _ = self._run([job], now=_dt(3, 0))
        self.assertEqual(fired, [])
        # Swallowed by policy, not by failure: count reset, no run recorded.
        self.assertEqual(store.cleared, [6])
        self.assertEqual(store.recorded, [])

    def test_bare_store_without_retry_methods_does_not_crash_loop(self):
        job = {"id": 7, "title": "Old double", "schedule_type": "daily",
               "retry_count": 0, "active_hours": None}
        fired = []
        event = threading.Event()

        def on_trigger(j):
            fired.append(j["id"])
            event.set()
            raise RuntimeError("fetch failed")

        store = _BareStore([[job]])
        sched = PcCronScheduler(store, on_trigger, poll_interval_sec=0.05)
        self._schedulers.append(sched)
        sched.start()
        self.assertTrue(event.wait(2.0))
        time.sleep(0.3)
        # Loop is still alive: a second poll returns [] without crashing.
        self.assertTrue(sched._thread.is_alive())
        sched.stop(timeout=2.0)
        self.assertEqual(fired, [7])

    def test_scheduler_staggers_different_jobs(self):
        # Run 83: the scheduler must pass the job id into the backoff, so
        # jobs that fail together spread their retries instead of all
        # retrying at the same second. Direct call — no thread needed.
        store = _ScriptedStore([[]])
        sched = PcCronScheduler(store, lambda j: None, poll_interval_sec=0.05)
        self._schedulers.append(sched)
        for jid in range(1, 21):
            job = {"id": jid, "title": f"J{jid}", "schedule_type": "daily",
                   "retry_count": 0}
            sched._handle_trigger_failure(job, RuntimeError("fetch failed"))
        self.assertEqual(len(store.scheduled), 20)
        delays = {delay for _, delay in store.scheduled}
        self.assertGreaterEqual(len(delays), 5)
        for _, delay in store.scheduled:
            self.assertGreaterEqual(delay, 22_500)
            self.assertLessEqual(delay, 37_500)

    def test_backoff_grows_with_retry_count(self):
        job = {"id": 8, "title": "Slow", "schedule_type": "daily",
               "retry_count": 2, "active_hours": None}

        def on_trigger(j):
            raise RuntimeError("timed out")

        _, store, _ = self._run([job], on_trigger=on_trigger)
        # Third retry attempt waits 120s (attempt index 3), staggered
        # +/- 25% since Run 83 — pin the window, not the exact second.
        self.assertEqual(len(store.scheduled), 1)
        self.assertEqual(store.scheduled[0][0], 8)
        self.assertGreaterEqual(store.scheduled[0][1], 90_000)
        self.assertLessEqual(store.scheduled[0][1], 150_000)
        self.assertEqual(store.recorded, [(8, OUTCOME_RETRY_SCHEDULED)])


if __name__ == "__main__":
    unittest.main()
