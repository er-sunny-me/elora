"""Tests for Run 105 — cron job ``maxRuns`` (OpenClaw ``maxRuns``).

Covers the budget normalizer, the store's create / poll-claim /
manual-consume / update paths, and the scheduler's manual run after
exhaustion. OpenClaw's contract (local clone
``~/workspace/agent-refs/openclaw``, MIT-licensed,
``src/cron/plugin-command-schedule.ts``): ``maxRuns`` is an integer
1–100, the stored job keeps a run counter, and once the count reaches
the budget the job is exhausted and retired (disabled, no next run).
Elora generalizes the budget from plugin command schedules to every
cron job; the count spends one run per *occurrence fired* (poll or
manual), never per retry attempt — and never for an occurrence the
active-hours gate skipped (Run 106).
"""

import os
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime
from unittest import mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.memory.cron_events import CRON_JOB_SKIPPED, CRON_JOB_UPDATED  # noqa: E402
from src.memory.cron_max_runs import (  # noqa: E402
    MAX_RUNS,
    MIN_RUNS,
    is_exhausted,
    normalize_max_runs,
)
from src.memory.cron_scheduler import (  # noqa: E402
    SKIPPED_ALREADY_RUNNING,
    SKIP_REASON_ALREADY_RUNNING,
    SKIP_REASON_OUTSIDE_ACTIVE_HOURS,
    PcCronScheduler,
)
from src.memory.memory_store import MemoryVectorStore  # noqa: E402

PAST_ONCE = "2020-01-01 00:00"


def _dt(hour, minute=0):
    return datetime(2026, 12, 7, hour, minute, 0)


def _force_due(store, job_id, when_ms):
    """Test-only hand-edit: move a job's next run into the past."""
    with store._connect() as conn:
        conn.execute(
            "UPDATE cron_jobs SET next_run_at = ? WHERE id = ?",
            (when_ms, job_id),
        )


def _set_next_run(store, job_id, when_ms):
    """Test-only hand-edit: move a job's next run to any time
    (an owner edit to a later time, for Run 111)."""
    with store._connect() as conn:
        conn.execute(
            "UPDATE cron_jobs SET next_run_at = ? WHERE id = ?",
            (when_ms, job_id),
        )


def _store(tmp, on_event=None):
    return MemoryVectorStore(
        db_path=os.path.join(tmp, "db"), on_event=on_event
    )


def _row(store, job_id):
    with store._connect() as conn:
        row = conn.execute(
            "SELECT * FROM cron_jobs WHERE id = ?", (job_id,)
        ).fetchone()
    return dict(row) if row else None


class TestNormalizeMaxRuns(unittest.TestCase):
    def test_none_means_unlimited(self):
        self.assertIsNone(normalize_max_runs(None))

    def test_bounds_are_accepted(self):
        self.assertEqual(normalize_max_runs(MIN_RUNS), 1)
        self.assertEqual(normalize_max_runs(MAX_RUNS), 100)

    def test_out_of_range_is_refused(self):
        self.assertIsNone(normalize_max_runs(0))
        self.assertIsNone(normalize_max_runs(101))
        self.assertIsNone(normalize_max_runs(-5))

    def test_floats_floor(self):
        self.assertEqual(normalize_max_runs(2.9), 2)
        self.assertEqual(normalize_max_runs(100.9), 100)

    def test_numeric_strings(self):
        self.assertEqual(normalize_max_runs("3"), 3)
        self.assertEqual(normalize_max_runs("  7 "), 7)

    def test_unusable_values(self):
        self.assertIsNone(normalize_max_runs(""))
        self.assertIsNone(normalize_max_runs("abc"))
        self.assertIsNone(normalize_max_runs("3x"))
        self.assertIsNone(normalize_max_runs(True))
        self.assertIsNone(normalize_max_runs([3]))
        self.assertIsNone(normalize_max_runs(1.5 - 2))  # -0.5 -> below 1


class TestIsExhausted(unittest.TestCase):
    def test_unlimited_never_exhausts(self):
        self.assertFalse(is_exhausted(1000, None))

    def test_at_and_past_budget(self):
        self.assertFalse(is_exhausted(4, 5))
        self.assertTrue(is_exhausted(5, 5))
        self.assertTrue(is_exhausted(6, 5))

    def test_zero_run_budget_is_exhausted(self):
        self.assertTrue(is_exhausted(0, 0))

    def test_non_integer_inputs_fail_closed_to_not_exhausted(self):
        self.assertFalse(is_exhausted("5", 5))
        self.assertFalse(is_exhausted(5, "5"))


class TestCreateMaxRuns(unittest.TestCase):
    def test_create_with_budget_stores_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp)
            res = store.create_cron_job(
                "Water", "drink water", "daily", "09:00", max_runs=3
            )
            self.assertTrue(res["ok"])
            self.assertEqual(res["maxRuns"], 3)
            self.assertEqual(res["runCount"], 0)
            job = store.get_cron_job(res["id"])
            self.assertEqual(job["max_runs"], 3)
            self.assertEqual(job["run_count"], 0)

    def test_create_without_budget_is_unlimited(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp)
            res = store.create_cron_job("Water", "drink", "daily", "09:00")
            self.assertIsNone(res["maxRuns"])
            self.assertEqual(res["runCount"], 0)
            self.assertIsNone(store.get_cron_job(res["id"])["max_runs"])

    def test_create_refuses_bad_budget_and_creates_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp)
            for bad in (0, 101, -1, "abc", True, 2.5 + 100):
                with self.assertRaises(ValueError, msg=f"max_runs={bad!r}"):
                    store.create_cron_job(
                        "Bad", "do it", "daily", "09:00", max_runs=bad
                    )
            self.assertEqual(store.list_cron_jobs(), [])

    def test_create_accepts_numeric_string(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp)
            res = store.create_cron_job(
                "Water", "drink", "daily", "09:00", max_runs="3"
            )
            self.assertEqual(res["maxRuns"], 3)


class TestPollMaxRuns(unittest.TestCase):
    def setUp(self):
        self._schedulers = []

    def tearDown(self):
        for sched in self._schedulers:
            try:
                sched.stop(timeout=2.0)
            except Exception:
                pass

    def _sched(self, store, on_trigger):
        sched = PcCronScheduler(
            store,
            on_trigger,
            poll_interval_sec=60.0,
            now_fn=lambda: datetime.now(),
        )
        self._schedulers.append(sched)
        return sched

    def _interval_job(self, store, max_runs):
        res = store.create_cron_job(
            "Ping", "ping", "interval", "1m", max_runs=max_runs
        )
        return res["id"], res["nextRunAt"]

    def test_poll_claim_spends_nothing_the_fire_spends(self):
        # Run 106 (deliberate semantic change — Run 105 pinned the
        # opposite): the poll claim only advances the schedule now;
        # the run is spent in _fire_job when the job actually fires.
        # A poll that is never fired (gate skip, crash between poll
        # and fire) charges nothing.
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp)
            jid, nxt = self._interval_job(store, 5)
            due = store.poll_due_jobs(now_ms=nxt + 1000)
            self.assertEqual([d["id"] for d in due], [jid])
            self.assertEqual(due[0]["run_count"], 0)
            job = _row(store, jid)
            self.assertEqual(job["run_count"], 0)
            self.assertEqual(job["enabled"], 1)
            self.assertGreater(job["next_run_at"], nxt)
            # Firing that same claim spends run 1.
            fired = []
            sched = self._sched(store, lambda j: fired.append(j["id"]))
            result = sched._fire_job(due[0])
            self.assertTrue(result["ran"])
            self.assertEqual(fired, [jid])
            self.assertEqual(_row(store, jid)["run_count"], 1)

    def test_poll_retires_at_the_last_run_and_never_fires_again(self):
        # Run 106 rewrite: the poll no longer retires — the fire
        # does. The retiring spend also puts next_run_at back to the
        # pre-advance value (Run 105's display invariant: the card
        # always shows the next run, so a dead job must not show a
        # tomorrow that will never come).
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp)
            jid, nxt = self._interval_job(store, 2)
            fired = []
            sched = self._sched(store, lambda j: fired.append(j["id"]))
            # First occurrence: poll advances, fire spends run 1.
            due = store.poll_due_jobs(now_ms=nxt + 1000)
            self.assertEqual(len(due), 1)
            first_next = _row(store, jid)["next_run_at"]
            self.assertGreater(first_next, nxt)
            self.assertEqual(_row(store, jid)["run_count"], 0)
            self.assertTrue(sched._fire_job(due[0])["ran"])
            self.assertEqual(_row(store, jid)["run_count"], 1)
            self.assertEqual(_row(store, jid)["enabled"], 1)
            # Second occurrence: poll advances again, fire spends run
            # 2 — the last — and retires; next_run_at goes back to
            # where the second claim found it.
            due = store.poll_due_jobs(now_ms=first_next + 1000)
            self.assertEqual(len(due), 1)
            self.assertEqual(due[0]["run_count"], 1)
            self.assertTrue(sched._fire_job(due[0])["ran"])
            job = _row(store, jid)
            self.assertEqual(job["run_count"], 2)
            self.assertEqual(job["enabled"], 0)
            self.assertEqual(job["next_run_at"], first_next)
            # A third poll far in the future finds nothing to fire.
            due = store.poll_due_jobs(now_ms=first_next + 600_000)
            self.assertEqual(due, [])
            self.assertEqual(_row(store, jid)["run_count"], 2)

    def test_retry_of_the_same_occurrence_does_not_spend_again(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp)
            jid, nxt = self._interval_job(store, 5)
            fired = []
            sched = self._sched(store, lambda j: fired.append(j["id"]))
            due = store.poll_due_jobs(now_ms=nxt + 1000)
            self.assertEqual(len(due), 1)
            # The poll alone spends nothing; the fire spends run 1.
            self.assertEqual(_row(store, jid)["run_count"], 0)
            self.assertTrue(sched._fire_job(due[0])["ran"])
            self.assertEqual(_row(store, jid)["run_count"], 1)
            # The occurrence failed transiently: its retry is due a
            # second later, long before the next occurrence.
            store.schedule_retry(jid, 1000, now_ms=nxt + 1000)
            due = store.poll_due_jobs(now_ms=nxt + 2001)
            self.assertEqual(len(due), 1)
            self.assertTrue(due[0]["is_retry"])
            self.assertEqual(due[0]["run_count"], 1)
            # The retry fire spends nothing — same occurrence.
            self.assertTrue(sched._fire_job(due[0])["ran"])
            self.assertEqual(_row(store, jid)["run_count"], 1)
            self.assertEqual(len(fired), 2)

    def test_poll_retires_a_hand_edited_exhausted_row_without_firing(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp)
            jid, nxt = self._interval_job(store, 2)
            # Simulate a row the budget rules never produced: spent
            # but still enabled with a future next run.
            with store._connect() as conn:
                conn.execute(
                    "UPDATE cron_jobs SET run_count = 2 WHERE id = ?",
                    (jid,),
                )
            due = store.poll_due_jobs(now_ms=nxt + 1000)
            self.assertEqual(due, [])
            job = _row(store, jid)
            self.assertEqual(job["enabled"], 0)
            self.assertEqual(job["run_count"], 2)
            self.assertEqual(job["next_run_at"], nxt)

    def test_once_job_with_budget_of_one_counts_its_only_run(self):
        # Run 106 rewrite: the poll still consumes the one-shot
        # (disables it — it has no next occurrence), but its one run
        # is spent by the fire, not the claim. A one-shot the gate
        # skips is recorded as skipped with its budget untouched.
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp)
            res = store.create_cron_job(
                "Once", "do it", "once", PAST_ONCE, max_runs=1
            )
            fired = []
            sched = self._sched(store, lambda j: fired.append(j["id"]))
            due = store.poll_due_jobs()
            self.assertEqual([d["id"] for d in due], [res["id"]])
            job = _row(store, res["id"])
            self.assertEqual(job["run_count"], 0)
            self.assertEqual(job["enabled"], 0)
            self.assertTrue(sched._fire_job(due[0])["ran"])
            self.assertEqual(fired, [res["id"]])
            job = _row(store, res["id"])
            self.assertEqual(job["run_count"], 1)
            self.assertEqual(job["enabled"], 0)


class TestManualMaxRuns(unittest.TestCase):
    def setUp(self):
        self._schedulers = []

    def tearDown(self):
        for sched in self._schedulers:
            try:
                sched.stop(timeout=2.0)
            except Exception:
                pass

    def _sched(self, store, on_trigger):
        sched = PcCronScheduler(
            store,
            on_trigger,
            poll_interval_sec=60.0,
            now_fn=lambda: datetime.now(),
        )
        self._schedulers.append(sched)
        return sched

    def test_manual_run_spends_the_budget_then_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp)
            res = store.create_cron_job(
                "Ping", "ping", "interval", "1m", max_runs=1
            )
            fired = []
            sched = self._sched(store, lambda j: fired.append(j["id"]))
            first = sched.run_job_now(res["id"])
            self.assertTrue(first["ran"])
            self.assertEqual(fired, [res["id"]])
            job = _row(store, res["id"])
            self.assertEqual(job["run_count"], 1)
            self.assertEqual(job["enabled"], 0)
            second = sched.run_job_now(res["id"])
            self.assertFalse(second["ran"])
            self.assertEqual(second["reason"], "disabled")
            self.assertEqual(fired, [res["id"]])

    def test_two_manual_runs_spend_a_budget_of_two(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp)
            res = store.create_cron_job(
                "Ping", "ping", "interval", "1m", max_runs=2
            )
            fired = []
            sched = self._sched(store, lambda j: fired.append(j["id"]))
            self.assertTrue(sched.run_job_now(res["id"])["ran"])
            self.assertTrue(sched.run_job_now(res["id"])["ran"])
            self.assertEqual(len(fired), 2)
            self.assertEqual(_row(store, res["id"])["run_count"], 2)
            third = sched.run_job_now(res["id"])
            self.assertFalse(third["ran"])
            self.assertEqual(third["reason"], "disabled")

    def test_mark_cron_job_fired_spends_and_retires(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp)
            res = store.create_cron_job(
                "Ping", "ping", "interval", "1m", max_runs=2
            )
            self.assertTrue(store.mark_cron_job_fired(res["id"]))
            job = _row(store, res["id"])
            self.assertEqual(job["run_count"], 1)
            self.assertEqual(job["enabled"], 1)
            self.assertTrue(store.mark_cron_job_fired(res["id"]))
            job = _row(store, res["id"])
            self.assertEqual(job["run_count"], 2)
            self.assertEqual(job["enabled"], 0)

    def test_mark_cron_job_fired_restores_next_run_on_retire(self):
        # Run 106: when the spend retires the job, the passed
        # next_run_at_ms (the poll dict's pre-advance value) is put
        # back — the card always shows the next run, so a dead job
        # must not show a future one. A non-retiring spend, and a
        # call without the value, leave next_run_at alone.
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp)
            res = store.create_cron_job(
                "Ping", "ping", "interval", "1m", max_runs=2
            )
            jid = res["id"]
            advanced = _row(store, jid)["next_run_at"]
            future = advanced + 3_600_000
            _force_due(store, jid, future)
            # First spend: not retiring — next_run_at untouched.
            self.assertTrue(
                store.mark_cron_job_fired(jid, next_run_at_ms=advanced)
            )
            job = _row(store, jid)
            self.assertEqual(job["run_count"], 1)
            self.assertEqual(job["enabled"], 1)
            self.assertEqual(job["next_run_at"], future)
            # Second spend: retires — next_run_at goes back.
            self.assertTrue(
                store.mark_cron_job_fired(jid, next_run_at_ms=advanced)
            )
            job = _row(store, jid)
            self.assertEqual(job["run_count"], 2)
            self.assertEqual(job["enabled"], 0)
            self.assertEqual(job["next_run_at"], advanced)
            # Without the value the row is untouched the same way.
            res2 = store.create_cron_job(
                "Pong", "pong", "interval", "1m", max_runs=1
            )
            jid2 = res2["id"]
            before = _row(store, jid2)["next_run_at"]
            self.assertTrue(store.mark_cron_job_fired(jid2))
            job2 = _row(store, jid2)
            self.assertEqual(job2["run_count"], 1)
            self.assertEqual(job2["enabled"], 0)
            self.assertEqual(job2["next_run_at"], before)

    def test_transient_failure_of_the_final_run_still_retries(self):
        # The fire spent the job's only run and retired it — but the
        # trigger failed transiently, so the same occurrence must still
        # get its retry (Run 81), and only after the retry fires does
        # the job retire for good. Without the Run 105 schedule_retry
        # fix the retry was scheduled on a disabled job and never
        # polled — silently lost.
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp)
            res = store.create_cron_job(
                "Ping", "ping", "interval", "1m", max_runs=1
            )
            jid, nxt = res["id"], res["nextRunAt"]
            attempts = []

            def flaky_trigger(job):
                attempts.append(job["id"])
                if len(attempts) == 1:
                    raise TimeoutError("connection timed out")

            sched = self._sched(store, flaky_trigger)
            due = store.poll_due_jobs(now_ms=nxt + 1000)
            self.assertEqual(len(due), 1)
            # Run 106: the poll no longer disables or spends — the
            # fire does that, below.
            self.assertEqual(_row(store, jid)["enabled"], 1)
            self.assertEqual(_row(store, jid)["run_count"], 0)
            first = sched._fire_job(due[0])
            self.assertTrue(first["ran"])
            self.assertFalse(first["ok"])
            # The retry was scheduled AND the job re-enabled for it.
            job = _row(store, jid)
            self.assertEqual(job["enabled"], 1)
            self.assertIsNotNone(job["retry_at"])
            self.assertEqual(job["run_count"], 1)
            # The retry fires (same occurrence — no second run spent)...
            due = store.poll_due_jobs(now_ms=job["retry_at"] + 1)
            self.assertEqual(len(due), 1)
            self.assertTrue(due[0]["is_retry"])
            second = sched._fire_job(due[0])
            self.assertTrue(second["ran"])
            self.assertTrue(second["ok"])
            self.assertEqual(len(attempts), 2)
            self.assertEqual(_row(store, jid)["run_count"], 1)
            # ...and the retry's success retires the job AT ONCE (Run
            # 107 — deliberate semantic change; Run 105 pinned the
            # next poll doing it). No window is left for a manual run
            # to spend a (max+1)-th run: the very next call is
            # refused as disabled, and a later poll finds nothing.
            job = _row(store, jid)
            self.assertEqual(job["enabled"], 0)
            self.assertIsNone(job["retry_at"])
            self.assertEqual(job["retry_count"], 0)
            refused = sched.run_job_now(jid)
            self.assertFalse(refused["ran"])
            self.assertEqual(refused["reason"], "disabled")
            self.assertEqual(len(attempts), 2)
            job = store.get_cron_job(jid)
            due = store.poll_due_jobs(now_ms=job["next_run_at"] + 1000)
            self.assertEqual(due, [])
            self.assertEqual(_row(store, jid)["enabled"], 0)


class TestSpentJobNeverFiresAgain(unittest.TestCase):
    """Run 107 — a spent job can never fire a (max+1)-th time.

    OpenClaw's contract (local clone ``~/workspace/agent-refs/openclaw``,
    MIT-licensed, ``src/cron/plugin-command-schedule.ts`` +
    ``src/cron/store/run-queue.worker.ts``): the launch gate refuses with
    ``"cron: plugin command schedule maxRuns exhausted"`` once the count
    reaches the budget, and the final launch retires the job in the same
    transaction — "the job cannot be scheduled or forced again". Elora
    had two windows that broke that promise: a manual run fired while a
    spent job's final retry was still pending (the retry had re-enabled
    it), and a scheduled fire whose stale poll claim landed after a
    manual run spent the last run. Both are closed here — the spend
    itself refuses an exhausted job, and a successful final retry
    retires the job at once instead of waiting for the next poll (Run
    105 limitation (83)).
    """

    def setUp(self):
        self._schedulers = []

    def tearDown(self):
        for sched in self._schedulers:
            try:
                sched.stop(timeout=2.0)
            except Exception:
                pass

    def _sched(self, store, on_trigger):
        sched = PcCronScheduler(
            store,
            on_trigger,
            poll_interval_sec=60.0,
            now_fn=lambda: datetime.now(),
        )
        self._schedulers.append(sched)
        return sched

    def _spent_job_with_pending_retry(self, store, sched):
        """Budget-1 job whose only run failed transiently: its retry is
        pending, the job is re-enabled, and the budget is spent."""
        res = store.create_cron_job("Ping", "ping", "interval", "1m", max_runs=1)
        jid, nxt = res["id"], res["nextRunAt"]
        attempts = []

        def flaky_trigger(job):
            attempts.append(job["id"])
            if len(attempts) == 1:
                raise TimeoutError("connection timed out")

        sched.on_trigger = flaky_trigger
        due = store.poll_due_jobs(now_ms=nxt + 1000)
        self.assertEqual(len(due), 1)
        first = sched._fire_job(due[0])
        self.assertTrue(first["ran"])
        self.assertFalse(first["ok"])
        job = _row(store, jid)
        self.assertEqual(job["enabled"], 1)
        self.assertEqual(job["run_count"], 1)
        self.assertIsNotNone(job["retry_at"])
        return jid, attempts

    def test_manual_run_while_final_retry_pending_is_refused(self):
        # The (83) window's first half: the retry re-enabled a spent
        # job, and a manual "run now" in that window used to spend a
        # (max+1)-th run and fire. Now the spend refuses, the trigger
        # never runs, the count stays at 1 — and the pending retry can
        # still fire afterwards, because it spends nothing.
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp)
            fired = []
            sched = self._sched(store, lambda j: fired.append(j["id"]))
            jid, attempts = self._spent_job_with_pending_retry(store, sched)
            refused = sched.run_job_now(jid)
            self.assertFalse(refused["ran"])
            self.assertEqual(refused["reason"], "budget-exhausted")
            self.assertEqual(attempts, [jid])
            self.assertEqual(fired, [])
            job = _row(store, jid)
            self.assertEqual(job["run_count"], 1)
            self.assertEqual(job["enabled"], 1)
            self.assertIsNotNone(job["retry_at"])
            # The retry still fires (same occurrence) and then the job
            # retires at once — the manual refusal did not consume it.
            due = store.poll_due_jobs(now_ms=job["retry_at"] + 1)
            self.assertEqual(len(due), 1)
            self.assertTrue(due[0]["is_retry"])
            self.assertTrue(sched._fire_job(due[0])["ran"])
            self.assertEqual(len(attempts), 2)
            self.assertEqual(_row(store, jid)["run_count"], 1)
            self.assertEqual(_row(store, jid)["enabled"], 0)

    def test_queued_manual_run_while_final_retry_pending_is_refused(self):
        # Same refusal through the queued path (Run 91): the enqueue is
        # admitted (the job is enabled), but the worker's fire is
        # refused by the spend — the run record carries the reason
        # instead of a second trigger.
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp)
            fired = []
            sched = self._sched(store, lambda j: fired.append(j["id"]))
            jid, attempts = self._spent_job_with_pending_retry(store, sched)
            admitted = sched.enqueue_job_run(jid)
            self.assertTrue(admitted.get("enqueued"))
            result = sched.wait_for_manual_run(
                admitted["runId"], timeout_sec=10.0
            )
            self.assertIsNotNone(result)
            self.assertFalse(result["ran"])
            self.assertEqual(result["reason"], "budget-exhausted")
            self.assertEqual(attempts, [jid])
            self.assertEqual(fired, [])
            self.assertEqual(_row(store, jid)["run_count"], 1)
            self.assertEqual(_row(store, jid)["enabled"], 1)

    def test_stale_poll_claim_after_manual_spent_the_last_run(self):
        # The second window: the poll claimed an occurrence, then a
        # manual run spent the job's last run and retired it. The
        # stale claim's fire is refused by the spend — the trigger
        # never runs, the count stays at the budget, and hooks see a
        # skip (Run 85: every skip is visible).
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp)
            res = store.create_cron_job("Ping", "ping", "interval", "1m", max_runs=1)
            jid, nxt = res["id"], res["nextRunAt"]
            fired = []
            events = []
            sched = self._sched(
                store, lambda j: fired.append(j["id"])
            )
            sched.on_event = lambda event, payload: events.append(
                (event, payload)
            )
            due = store.poll_due_jobs(now_ms=nxt + 1000)
            self.assertEqual(len(due), 1)
            self.assertTrue(sched.run_job_now(jid)["ran"])
            self.assertEqual(_row(store, jid)["run_count"], 1)
            self.assertEqual(_row(store, jid)["enabled"], 0)
            result = sched._fire_job(due[0])
            self.assertFalse(result["ran"])
            self.assertEqual(result["reason"], "budget-exhausted")
            self.assertEqual(fired, [jid])
            self.assertEqual(_row(store, jid)["run_count"], 1)
            skips = [
                payload
                for event, payload in events
                if event == CRON_JOB_SKIPPED
            ]
            self.assertEqual(len(skips), 1)
            self.assertEqual(skips[0].get("reason"), "budget_exhausted")

    def test_final_retry_success_with_raised_budget_does_not_retire(self):
        # The retire is conditional, not blind: if the owner raised the
        # budget while the retry was pending, the retry's success leaves
        # the job enabled — it still has runs left.
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp)
            fired = []
            sched = self._sched(store, lambda j: fired.append(j["id"]))
            jid, attempts = self._spent_job_with_pending_retry(store, sched)
            updated = store.update_cron_job(jid, max_runs=2)
            self.assertIsNotNone(updated)
            self.assertEqual(updated["maxRuns"], 2)
            self.assertEqual(_row(store, jid)["enabled"], 1)
            job = _row(store, jid)
            due = store.poll_due_jobs(now_ms=job["retry_at"] + 1)
            self.assertEqual(len(due), 1)
            self.assertTrue(due[0]["is_retry"])
            self.assertTrue(sched._fire_job(due[0])["ran"])
            self.assertEqual(len(attempts), 2)
            job = _row(store, jid)
            self.assertEqual(job["run_count"], 1)
            self.assertEqual(job["enabled"], 1)
            self.assertIsNone(job["retry_at"])
            # And the resumed job can still fire its next occurrence.
            due = store.poll_due_jobs(now_ms=job["next_run_at"] + 1000)
            self.assertEqual(len(due), 1)
            self.assertTrue(sched._fire_job(due[0])["ran"])
            self.assertEqual(_row(store, jid)["run_count"], 2)
            self.assertEqual(_row(store, jid)["enabled"], 0)

    def test_mark_cron_job_fired_refuses_an_exhausted_job(self):
        # Store level: the spend is the commit point — a hand-edited
        # exhausted row returns "exhausted" and the count never moves,
        # a missing job still returns False, and a normal spend still
        # returns True.
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp)
            res = store.create_cron_job("Ping", "ping", "interval", "1m", max_runs=1)
            jid = res["id"]
            with store._connect() as conn:
                conn.execute(
                    "UPDATE cron_jobs SET run_count = 1 WHERE id = ?", (jid,)
                )
            self.assertEqual(store.mark_cron_job_fired(jid), "exhausted")
            self.assertEqual(_row(store, jid)["run_count"], 1)
            self.assertFalse(store.mark_cron_job_fired(99999))
            res2 = store.create_cron_job(
                "Pong", "pong", "interval", "1m", max_runs=2
            )
            self.assertTrue(store.mark_cron_job_fired(res2["id"]))
            self.assertEqual(_row(store, res2["id"])["run_count"], 1)

    def test_retire_cron_job_if_exhausted(self):
        # Only a spent budgeted job retires; unlimited jobs and jobs
        # with budget left are untouched, and a missing job is False.
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp)
            spent = store.create_cron_job(
                "Spent", "x", "interval", "1m", max_runs=1
            )
            store.schedule_retry(spent["id"], 1000)
            with store._connect() as conn:
                conn.execute(
                    "UPDATE cron_jobs SET run_count = 1 WHERE id = ?",
                    (spent["id"],),
                )
            self.assertTrue(
                store.retire_cron_job_if_exhausted(spent["id"])
            )
            job = _row(store, spent["id"])
            self.assertEqual(job["enabled"], 0)
            self.assertIsNone(job["retry_at"])
            self.assertEqual(job["retry_count"], 0)
            # Retiring twice is a no-op the second time.
            self.assertFalse(
                store.retire_cron_job_if_exhausted(spent["id"])
            )
            fresh = store.create_cron_job(
                "Fresh", "x", "interval", "1m", max_runs=5
            )
            self.assertFalse(
                store.retire_cron_job_if_exhausted(fresh["id"])
            )
            self.assertEqual(_row(store, fresh["id"])["enabled"], 1)
            unlimited = store.create_cron_job(
                "Free", "x", "interval", "1m"
            )
            with store._connect() as conn:
                conn.execute(
                    "UPDATE cron_jobs SET run_count = 99 WHERE id = ?",
                    (unlimited["id"],),
                )
            self.assertFalse(
                store.retire_cron_job_if_exhausted(unlimited["id"])
            )
            self.assertEqual(_row(store, unlimited["id"])["enabled"], 1)
            self.assertFalse(store.retire_cron_job_if_exhausted(99999))


class TestFinalFailureRetiresSpentJob(unittest.TestCase):
    """Run 108 — a spent job retires the moment its final attempt fails.

    OpenClaw's contract (local clone ``~/workspace/agent-refs/openclaw``,
    MIT-licensed, ``src/cron/store/run-queue.worker.ts:494-517``): the
    launch transaction charges the budget AND retires the job in the
    same step, so a failed final attempt never leaves the job enabled.
    Elora retires at the settle point instead: Run 107 did it for a
    successful final retry; this run does it for a final failure (Run
    105 limitation (85)) — the job no longer sits enabled on its card
    until the next poll retires it. The retire is conditional: a job
    with budget left stays enabled for its next occurrence.
    """

    def setUp(self):
        self._schedulers = []

    def tearDown(self):
        for sched in self._schedulers:
            try:
                sched.stop(timeout=2.0)
            except Exception:
                pass

    def _sched(self, store, on_trigger):
        sched = PcCronScheduler(
            store,
            on_trigger,
            poll_interval_sec=60.0,
            now_fn=lambda: datetime.now(),
        )
        self._schedulers.append(sched)
        return sched

    def _first_failure(self, store, sched, max_runs, on_trigger):
        """Budgeted job whose first run failed transiently: its retry
        is pending, the run is spent, and the job is re-enabled for
        the retry."""
        res = store.create_cron_job(
            "Ping", "ping", "interval", "1m", max_runs=max_runs
        )
        jid, nxt = res["id"], res["nextRunAt"]
        sched.on_trigger = on_trigger
        due = store.poll_due_jobs(now_ms=nxt + 1000)
        self.assertEqual(len(due), 1)
        first = sched._fire_job(due[0])
        self.assertTrue(first["ran"])
        self.assertFalse(first["ok"])
        job = _row(store, jid)
        self.assertEqual(job["enabled"], 1)
        self.assertEqual(job["run_count"], 1)
        self.assertIsNotNone(job["retry_at"])
        return jid

    def test_final_retry_failure_retires_spent_job_at_once(self):
        # The (85) window's failure half: the retry re-enabled a spent
        # job, and its last retry failed for good. Without this run
        # the job sat enabled until the next poll's defensive retire —
        # and the card said "enabled" for a job that could never fire
        # again. Now it retires at the failure itself.
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp)
            attempts = []

            def always_fails(job):
                attempts.append(job["id"])
                raise TimeoutError("connection timed out")

            sched = self._sched(store, always_fails)
            with mock.patch("src.memory.cron_scheduler.MAX_RETRIES", 1):
                jid = self._first_failure(
                    store, sched, max_runs=1, on_trigger=always_fails
                )
                job = _row(store, jid)
                due = store.poll_due_jobs(now_ms=job["retry_at"] + 1)
                self.assertEqual(len(due), 1)
                self.assertTrue(due[0]["is_retry"])
                second = sched._fire_job(due[0])
                self.assertTrue(second["ran"])
                self.assertFalse(second["ok"])
                self.assertEqual(len(attempts), 2)
                # Retired AT ONCE — no window left for the next poll
                # to be the thing that disables it.
                job = _row(store, jid)
                self.assertEqual(job["enabled"], 0)
                self.assertIsNone(job["retry_at"])
                self.assertEqual(job["retry_count"], 0)
                self.assertEqual(job["run_count"], 1)
                refused = sched.run_job_now(jid)
                self.assertFalse(refused["ran"])
                self.assertEqual(refused["reason"], "disabled")
                self.assertEqual(len(attempts), 2)
                due = store.poll_due_jobs(now_ms=job["next_run_at"] + 1000)
                self.assertEqual(due, [])

    def test_final_retry_failure_with_budget_left_does_not_retire(self):
        # The retire is conditional, not blind: the same final
        # failure on a job with runs left leaves it enabled for its
        # next occurrence.
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp)
            attempts = []

            def fails_twice(job):
                attempts.append(job["id"])
                if len(attempts) <= 2:
                    raise TimeoutError("connection timed out")

            sched = self._sched(store, fails_twice)
            with mock.patch("src.memory.cron_scheduler.MAX_RETRIES", 1):
                jid = self._first_failure(
                    store, sched, max_runs=5, on_trigger=fails_twice
                )
                job = _row(store, jid)
                due = store.poll_due_jobs(now_ms=job["retry_at"] + 1)
                self.assertEqual(len(due), 1)
                self.assertTrue(due[0]["is_retry"])
                second = sched._fire_job(due[0])
                self.assertTrue(second["ran"])
                self.assertFalse(second["ok"])
                self.assertEqual(len(attempts), 2)
                job = _row(store, jid)
                self.assertEqual(job["enabled"], 1)
                self.assertIsNone(job["retry_at"])
                self.assertEqual(job["retry_count"], 0)
                self.assertEqual(job["run_count"], 1)
            # And the job still fires its next occurrence.
            job = _row(store, jid)
            due = store.poll_due_jobs(now_ms=job["next_run_at"] + 1000)
            self.assertEqual(len(due), 1)
            third = sched._fire_job(due[0])
            self.assertTrue(third["ran"])
            self.assertTrue(third["ok"])
            self.assertEqual(len(attempts), 3)
            self.assertEqual(_row(store, jid)["run_count"], 2)
            self.assertEqual(_row(store, jid)["enabled"], 1)

    def test_permanent_failure_of_spent_job_retires_at_once(self):
        # A fresh occurrence that fails permanently (no retry at all)
        # retires a spent job just the same — the settle point is the
        # failure, not the retry.
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp)
            res = store.create_cron_job(
                "Ping", "ping", "interval", "1m", max_runs=1
            )
            jid = res["id"]
            with store._connect() as conn:
                conn.execute(
                    "UPDATE cron_jobs SET run_count = 1 WHERE id = ?",
                    (jid,),
                )
            sched = self._sched(store, lambda j: None)
            sched._handle_trigger_failure(
                {
                    "id": jid,
                    "title": "Ping",
                    "schedule_type": "interval",
                    "retry_count": 0,
                },
                ValueError("invalid input: bad schedule"),
            )
            job = _row(store, jid)
            self.assertEqual(job["enabled"], 0)
            self.assertIsNone(job["retry_at"])
            self.assertEqual(job["retry_count"], 0)

    def test_permanent_failure_with_budget_left_does_not_retire(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp)
            res = store.create_cron_job(
                "Ping", "ping", "interval", "1m", max_runs=5
            )
            jid = res["id"]
            sched = self._sched(store, lambda j: None)
            sched._handle_trigger_failure(
                {
                    "id": jid,
                    "title": "Ping",
                    "schedule_type": "interval",
                    "retry_count": 0,
                },
                ValueError("invalid input: bad schedule"),
            )
            job = _row(store, jid)
            self.assertEqual(job["enabled"], 1)
            self.assertEqual(job["run_count"], 0)


class _StoreWithoutSpend:
    """Pre-Run-105 store double: no ``mark_cron_job_fired`` at all."""


class TestSkippedOccurrenceSpendsNothing(unittest.TestCase):
    """Run 106 — a skipped occurrence spends no run of the budget.

    The spend moved from the poll claim to the fire: the
    active-hours gate and the already-running race both sit before
    the spend, so neither charges the job. The spend itself is the
    same atomic method the manual path uses — so a store that
    cannot spend must not fire, and a store that cannot count at
    all still fires the way it used to.
    """

    def setUp(self):
        self._schedulers = []

    def tearDown(self):
        for sched in self._schedulers:
            try:
                sched.stop(timeout=2.0)
            except Exception:
                pass

    def _sched(self, store, on_trigger):
        sched = PcCronScheduler(
            store,
            on_trigger,
            poll_interval_sec=60.0,
            now_fn=lambda: datetime.now(),
        )
        self._schedulers.append(sched)
        return sched

    def test_active_hours_skip_spends_no_run_then_fires_inside_window(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp)
            res = store.create_cron_job(
                "Day job", "ping", "interval", "1s",
                active_hours="08:00-22:00", max_runs=5,
            )
            jid = res["id"]
            _force_due(store, jid, int(time.time() * 1000) - 5000)
            skipped = []
            fired = []
            fired_event = threading.Event()

            def on_trigger(job):
                fired.append(job["id"])
                fired_event.set()

            def on_event(event, payload):
                if event == CRON_JOB_SKIPPED:
                    skipped.append(payload)

            # 03:00 is outside the window: the loop claims the job
            # again and again, and every claim is skipped — none of
            # them spends a run.
            sched = PcCronScheduler(
                store, on_trigger, poll_interval_sec=0.05,
                now_fn=lambda: _dt(3, 0), on_event=on_event,
            )
            self._schedulers.append(sched)
            sched.start()
            deadline = time.time() + 5.0
            while time.time() < deadline and not any(
                p.get("reason") == SKIP_REASON_OUTSIDE_ACTIVE_HOURS
                for p in skipped
            ):
                time.sleep(0.05)
            sched.stop(timeout=2.0)
            self.assertEqual(fired, [])
            self.assertTrue(
                any(
                    p.get("reason") == SKIP_REASON_OUTSIDE_ACTIVE_HOURS
                    for p in skipped
                ),
                f"no outside-active-hours skip seen: {skipped}",
            )
            job = _row(store, jid)
            self.assertEqual(job["run_count"], 0)
            self.assertEqual(job["enabled"], 1)
            # The same job fires once the window opens — its budget is
            # intact, so this is run 1 of 5, not 2 of 5.
            _force_due(store, jid, int(time.time() * 1000) - 5000)
            sched2 = PcCronScheduler(
                store, on_trigger, poll_interval_sec=0.05,
                now_fn=lambda: _dt(10, 0), on_event=on_event,
            )
            self._schedulers.append(sched2)
            sched2.start()
            self.assertTrue(fired_event.wait(5.0))
            time.sleep(0.2)
            sched2.stop(timeout=2.0)
            self.assertEqual(fired, [jid])
            self.assertEqual(_row(store, jid)["run_count"], 1)
            self.assertEqual(_row(store, jid)["enabled"], 1)

    def test_already_running_skip_spends_no_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp)
            res = store.create_cron_job(
                "Ping", "ping", "interval", "1m", max_runs=5
            )
            jid, nxt = res["id"], res["nextRunAt"]
            due = store.poll_due_jobs(now_ms=nxt + 1000)
            self.assertEqual(len(due), 1)
            entered = threading.Event()
            release = threading.Event()
            fired = []

            def on_trigger(job):
                fired.append(job["id"])
                entered.set()
                release.wait(10.0)

            sched = self._sched(store, on_trigger)
            thread = threading.Thread(
                target=lambda: sched._fire_job(due[0]), daemon=True
            )
            try:
                thread.start()
                self.assertTrue(entered.wait(5.0))
                # The poll fire is in flight (run 1 spent). A racing
                # manual fire refuses at once and spends nothing.
                result = sched._fire_job(due[0], manual=True)
                self.assertFalse(result["ran"])
                self.assertEqual(result["reason"], "already-running")
                self.assertEqual(fired, [jid])
                self.assertEqual(_row(store, jid)["run_count"], 1)
            finally:
                release.set()
                thread.join(timeout=5.0)

    def test_spend_failure_does_not_fire(self):
        # A store that cannot record the spend is a broken store —
        # firing anyway would run the job without counting it and
        # silently overrun the budget, so the fire is refused.
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp)
            res = store.create_cron_job(
                "Ping", "ping", "interval", "1m", max_runs=5
            )
            jid, nxt = res["id"], res["nextRunAt"]
            fired = []
            sched = self._sched(store, lambda j: fired.append(j["id"]))
            due = store.poll_due_jobs(now_ms=nxt + 1000)
            self.assertEqual(len(due), 1)

            def _raising_spend(job_id, **kwargs):
                raise RuntimeError("store is broken")

            store.mark_cron_job_fired = _raising_spend
            result = sched._fire_job(due[0])
            self.assertFalse(result["ran"])
            self.assertEqual(result["reason"], "budget-spend-failed")
            self.assertEqual(fired, [])
            self.assertEqual(_row(store, jid)["run_count"], 0)

    def test_deleted_between_poll_and_fire_does_not_fire(self):
        # The spend is the commit point: if it reports the job gone
        # (deleted from the dashboard after the poll), the fire is
        # refused instead of running an action the owner cancelled.
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp)
            res = store.create_cron_job(
                "Ping", "ping", "interval", "1m", max_runs=5
            )
            jid, nxt = res["id"], res["nextRunAt"]
            fired = []
            sched = self._sched(store, lambda j: fired.append(j["id"]))
            due = store.poll_due_jobs(now_ms=nxt + 1000)
            self.assertEqual(len(due), 1)
            self.assertTrue(store.delete_cron_job(jid))
            result = sched._fire_job(due[0])
            self.assertFalse(result["ran"])
            self.assertEqual(result["reason"], "not_found")
            self.assertEqual(fired, [])

    def test_old_store_without_spend_method_still_fires(self):
        # Run 81's getattr-guard precedent: a store double from
        # before the budget existed has no way to count runs — the
        # job fires uncounted rather than refusing a job that used
        # to run.
        fired = []
        sched = PcCronScheduler(
            _StoreWithoutSpend(),
            lambda j: fired.append(j["id"]),
            poll_interval_sec=60.0,
            now_fn=lambda: datetime.now(),
        )
        self._schedulers.append(sched)
        job = {"id": 7, "title": "Old", "schedule_type": "daily",
               "next_run_at": 123}
        result = sched._fire_job(job)
        self.assertTrue(result["ran"])
        self.assertTrue(result["ok"])
        self.assertEqual(fired, [7])


class TestAlreadyRunningOneShotRestoresClaim(unittest.TestCase):
    """Run 112 — a one-shot that loses the already-running race is
    restored, not consumed (Run 105 limitation (89)).

    OpenClaw has no such shape: its claim, budget check and charge
    share one transaction (``src/cron/store/run-queue.worker.ts`` —
    "The guard, receipt activation, and monotonic charge share this
    transaction"), so a launch that never starts leaves no claim to
    put back. Elora's poll claim already disabled the one-shot
    before the race was lost, so the occurrence used to vanish: the
    skip was recorded, the budget unspent, but the job never fired.
    Now the scheduler puts the claim back (the Run 109 restore), so
    the next poll re-claims the same occurrence and fires it once
    the in-flight fire finishes.

    The race is built the way production reaches it: the poll claims
    the one-shot, and a manual run — which re-read the job enabled
    before the claim landed — holds the in-flight slot while the
    poll fire loses it. The manual run is a different occurrence
    (an extra run the owner asked for), so restoring the scheduled
    one means the action runs once for the manual run and once for
    the scheduled occurrence, never twice for the same one.
    """

    def setUp(self):
        self._schedulers = []

    def tearDown(self):
        for sched in self._schedulers:
            try:
                sched.stop(timeout=2.0)
            except Exception:
                pass

    def _sched(self, store, on_trigger, on_event=None):
        sched = PcCronScheduler(
            store,
            on_trigger,
            poll_interval_sec=60.0,
            now_fn=lambda: datetime.now(),
            on_event=on_event,
        )
        self._schedulers.append(sched)
        return sched

    def _outcomes(self, store, job_id):
        with store._connect() as conn:
            rows = conn.execute(
                "SELECT outcome FROM cron_runs WHERE job_id = ? "
                "ORDER BY id",
                (job_id,),
            ).fetchall()
        return [r[0] for r in rows]

    def test_already_running_one_shot_restores_claim_and_refires(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp)
            res = store.create_cron_job("Once", "do it", "once", PAST_ONCE)
            jid = res["id"]
            fired = []
            skipped = []
            entered = threading.Event()
            release = threading.Event()

            def on_trigger(job):
                fired.append(job["id"])
                entered.set()
                release.wait(10.0)

            def on_event(event, payload):
                if event == CRON_JOB_SKIPPED:
                    skipped.append(payload)

            sched = self._sched(store, on_trigger, on_event=on_event)
            due = store.poll_due_jobs()
            self.assertEqual(len(due), 1)
            self.assertEqual(_row(store, jid)["enabled"], 0)
            # The manual run holds the in-flight slot (it re-read the
            # job enabled before the poll claim landed).
            thread = threading.Thread(
                target=lambda: sched._fire_job(due[0], manual=True),
                daemon=True,
            )
            try:
                thread.start()
                self.assertTrue(entered.wait(5.0))
                # The scheduled occurrence loses the race — but the
                # claim is put back instead of the job being consumed.
                result = sched._fire_job(due[0])
                self.assertFalse(result["ran"])
                self.assertEqual(result["reason"], "already-running")
                self.assertEqual(
                    self._outcomes(store, jid),
                    [SKIPPED_ALREADY_RUNNING],
                )
                self.assertTrue(
                    any(
                        p.get("reason") == SKIP_REASON_ALREADY_RUNNING
                        for p in skipped
                    ),
                    f"no already-running skip event seen: {skipped}",
                )
                self.assertEqual(_row(store, jid)["enabled"], 1)
                self.assertEqual(_row(store, jid)["run_count"], 1)
            finally:
                release.set()
                thread.join(timeout=5.0)
            # Once the manual run finishes, the next poll re-claims
            # the same occurrence and fires it: the action ran once
            # for the manual run and once for the scheduled one.
            due2 = store.poll_due_jobs()
            self.assertEqual([d["id"] for d in due2], [jid])
            self.assertTrue(sched._fire_job(due2[0])["ran"])
            self.assertEqual(fired, [jid, jid])
            job = _row(store, jid)
            self.assertEqual(job["run_count"], 2)
            self.assertEqual(job["enabled"], 0)

    def test_already_running_retry_one_shot_is_not_restored(self):
        # A skipped retry keeps the old behaviour (Run 110's deliberate
        # choice for active-hours skips): restoring it would fight the
        # retry ladder, so the job stays disabled and the retry is gone.
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp)
            res = store.create_cron_job("Once", "do it", "once", PAST_ONCE)
            jid = res["id"]
            fired = []
            entered = threading.Event()
            release = threading.Event()

            def on_trigger(job):
                fired.append(job["id"])
                entered.set()
                release.wait(10.0)

            sched = self._sched(store, on_trigger)
            due = store.poll_due_jobs()
            self.assertEqual(len(due), 1)
            thread = threading.Thread(
                target=lambda: sched._fire_job(due[0]), daemon=True
            )
            try:
                thread.start()
                self.assertTrue(entered.wait(5.0))
                retry_dict = dict(due[0], is_retry=True)
                result = sched._fire_job(retry_dict)
                self.assertFalse(result["ran"])
                self.assertEqual(result["reason"], "already-running")
                self.assertEqual(
                    self._outcomes(store, jid),
                    [SKIPPED_ALREADY_RUNNING],
                )
                # No restore: the job stays consumed.
                self.assertEqual(_row(store, jid)["enabled"], 0)
            finally:
                release.set()
                thread.join(timeout=5.0)
            self.assertEqual(store.poll_due_jobs(), [])
            self.assertEqual(fired, [jid])

    def test_already_running_recurring_occurrence_stays_lost(self):
        # Only a one-shot is restored: a recurring occurrence that
        # loses the race is still lost (its next run already advanced
        # — the same as an active-hours skip for a recurring job),
        # and the job waits for its next occurrence.
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp)
            res = store.create_cron_job("Ping", "ping", "interval", "1m")
            jid, nxt = res["id"], res["nextRunAt"]
            fired = []
            entered = threading.Event()
            release = threading.Event()

            def on_trigger(job):
                fired.append(job["id"])
                entered.set()
                release.wait(10.0)

            sched = self._sched(store, on_trigger)
            due = store.poll_due_jobs(now_ms=nxt + 1000)
            self.assertEqual(len(due), 1)
            advanced = _row(store, jid)["next_run_at"]
            self.assertGreater(advanced, nxt)
            thread = threading.Thread(
                target=lambda: sched._fire_job(due[0]), daemon=True
            )
            try:
                thread.start()
                self.assertTrue(entered.wait(5.0))
                result = sched._fire_job(due[0])
                self.assertFalse(result["ran"])
                self.assertEqual(result["reason"], "already-running")
                # The next run was not pulled back.
                self.assertEqual(_row(store, jid)["next_run_at"], advanced)
                self.assertEqual(_row(store, jid)["run_count"], 1)
            finally:
                release.set()
                thread.join(timeout=5.0)
            self.assertEqual(store.poll_due_jobs(now_ms=nxt + 1000), [])
            self.assertEqual(fired, [jid])

    def test_restore_is_best_effort_without_method(self):
        # A pre-Run-109 store double has no restore method: the skip
        # stands exactly as before (the occurrence is lost), and
        # nothing raises out of the already-running branch.
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp)
            res = store.create_cron_job("Once", "do it", "once", PAST_ONCE)
            jid = res["id"]
            fired = []
            entered = threading.Event()
            release = threading.Event()

            def on_trigger(job):
                fired.append(job["id"])
                entered.set()
                release.wait(10.0)

            sched = self._sched(store, on_trigger)
            due = store.poll_due_jobs()
            self.assertEqual(len(due), 1)
            thread = threading.Thread(
                target=lambda: sched._fire_job(due[0], manual=True),
                daemon=True,
            )
            store.restore_cron_job_claim = None
            try:
                thread.start()
                self.assertTrue(entered.wait(5.0))
                result = sched._fire_job(due[0])
                self.assertFalse(result["ran"])
                self.assertEqual(result["reason"], "already-running")
                self.assertEqual(_row(store, jid)["enabled"], 0)
            finally:
                release.set()
                thread.join(timeout=5.0)
                del store.restore_cron_job_claim


class TestAlreadyRunningSkipDeduped(unittest.TestCase):
    """Run 113 — a restored one-shot that keeps losing the race
    records its skip once per occurrence, not once per poll
    (Run 112 limitation (92)).

    OpenClaw never re-skips the same occurrence — its claim, budget
    check and charge share one transaction (``src/cron/store/
    run-queue.worker.ts``) — but it still treats repeats as one
    incident: ``src/cron/service/timer-outcomes.ts`` counts
    ``job.state.consecutiveSkipped`` and ``src/cron/service/
    failure-alerts.ts`` alerts on the count, not on N separate
    rows. Elora's restore (Run 112) re-enables the one-shot, so
    every poll re-claimed it and wrote another
    ``skipped_already_running`` row + ``cron:job:skipped`` event
    while the in-flight fire ran — and ``cron_runs`` keeps only 50
    rows per job, so a long macro evicted the job's real history.
    Now the scheduler notes the first skip per (job, occurrence)
    and only a debug line follows until the occurrence fires or a
    new one is claimed.
    """

    def setUp(self):
        self._schedulers = []

    def tearDown(self):
        for sched in self._schedulers:
            try:
                sched.stop(timeout=2.0)
            except Exception:
                pass

    def _sched(self, store, on_trigger, on_event=None):
        sched = PcCronScheduler(
            store,
            on_trigger,
            poll_interval_sec=60.0,
            now_fn=lambda: datetime.now(),
            on_event=on_event,
        )
        self._schedulers.append(sched)
        return sched

    def _outcomes(self, store, job_id):
        with store._connect() as conn:
            rows = conn.execute(
                "SELECT outcome FROM cron_runs WHERE job_id = ? "
                "ORDER BY id",
                (job_id,),
            ).fetchall()
        return [r[0] for r in rows]

    def test_repeated_skips_of_restored_one_shot_record_once(self):
        # The Run 112 scenario, stretched: a long manual fire holds
        # the slot while three polls in a row re-claim the restored
        # one-shot and lose the race. Only the first skip is a row
        # + an event; the claim is still put back every time, so the
        # occurrence fires once the slot frees.
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp)
            res = store.create_cron_job("Once", "do it", "once", PAST_ONCE)
            jid = res["id"]
            fired = []
            skipped = []
            entered = threading.Event()
            release = threading.Event()

            def on_trigger(job):
                fired.append(job["id"])
                entered.set()
                release.wait(10.0)

            def on_event(event, payload):
                if event == CRON_JOB_SKIPPED:
                    skipped.append(payload)

            sched = self._sched(store, on_trigger, on_event=on_event)
            due = store.poll_due_jobs()
            self.assertEqual(len(due), 1)
            thread = threading.Thread(
                target=lambda: sched._fire_job(due[0], manual=True),
                daemon=True,
            )
            try:
                thread.start()
                self.assertTrue(entered.wait(5.0))
                for _ in range(3):
                    result = sched._fire_job(due[0])
                    self.assertFalse(result["ran"])
                    self.assertEqual(result["reason"], "already-running")
                self.assertEqual(
                    self._outcomes(store, jid),
                    [SKIPPED_ALREADY_RUNNING],
                )
                self.assertEqual(len(skipped), 1)
                self.assertEqual(
                    skipped[0].get("reason"), SKIP_REASON_ALREADY_RUNNING
                )
                # The restore still ran every poll: the job is
                # enabled and the budget unspent by the skips.
                self.assertEqual(_row(store, jid)["enabled"], 1)
                self.assertEqual(_row(store, jid)["run_count"], 1)
            finally:
                release.set()
                thread.join(timeout=5.0)
            due2 = store.poll_due_jobs()
            self.assertEqual([d["id"] for d in due2], [jid])
            self.assertTrue(sched._fire_job(due2[0])["ran"])
            self.assertEqual(fired, [jid, jid])
            self.assertEqual(_row(store, jid)["run_count"], 2)
            self.assertEqual(_row(store, jid)["enabled"], 0)

    def test_two_one_shot_jobs_skip_independently(self):
        # The dedupe key is per (job, occurrence): one job's skip
        # never suppresses another job's first skip.
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp)
            res_a = store.create_cron_job("A", "do a", "once", PAST_ONCE)
            res_b = store.create_cron_job("B", "do b", "once", PAST_ONCE)
            jid_a, jid_b = res_a["id"], res_b["id"]
            fired = []
            skipped = []

            def on_trigger(job):
                fired.append(job["id"])

            def on_event(event, payload):
                if event == CRON_JOB_SKIPPED:
                    skipped.append(payload)

            sched = self._sched(store, on_trigger, on_event=on_event)
            due = {d["id"]: d for d in store.poll_due_jobs()}
            self.assertEqual(set(due), {jid_a, jid_b})
            for jid in (jid_a, jid_b):
                entered = threading.Event()
                release = threading.Event()

                def holding_trigger(job, _e=entered, _r=release):
                    _e.set()
                    _r.wait(10.0)

                sched.on_trigger = holding_trigger
                thread = threading.Thread(
                    target=lambda _d=due[jid]: sched._fire_job(_d, manual=True),
                    daemon=True,
                )
                try:
                    thread.start()
                    self.assertTrue(entered.wait(5.0))
                    # Job A is skipped twice, job B once — each
                    # job's first skip is still its own row + event.
                    for _ in range(2 if jid == jid_a else 1):
                        result = sched._fire_job(due[jid])
                        self.assertFalse(result["ran"])
                        self.assertEqual(result["reason"], "already-running")
                finally:
                    release.set()
                    thread.join(timeout=5.0)
                sched.on_trigger = on_trigger
            self.assertEqual(
                self._outcomes(store, jid_a), [SKIPPED_ALREADY_RUNNING]
            )
            self.assertEqual(
                self._outcomes(store, jid_b), [SKIPPED_ALREADY_RUNNING]
            )
            self.assertEqual(len(skipped), 2)
            self.assertEqual(
                {p.get("jobId") for p in skipped}, {jid_a, jid_b}
            )

    def test_recurring_skips_are_never_deduped(self):
        # A recurring occurrence's next run advances on every claim,
        # so each skip is already a different occurrence: both are
        # still emitted, exactly as before Run 113.
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp)
            res = store.create_cron_job("Ping", "ping", "interval", "1m")
            jid, nxt = res["id"], res["nextRunAt"]
            fired = []
            skipped = []
            entered = threading.Event()
            release = threading.Event()

            def on_trigger(job):
                fired.append(job["id"])
                entered.set()
                release.wait(10.0)

            def on_event(event, payload):
                if event == CRON_JOB_SKIPPED:
                    skipped.append(payload)

            sched = self._sched(store, on_trigger, on_event=on_event)
            due = store.poll_due_jobs(now_ms=nxt + 1000)
            self.assertEqual(len(due), 1)
            thread = threading.Thread(
                target=lambda: sched._fire_job(due[0]), daemon=True
            )
            try:
                thread.start()
                self.assertTrue(entered.wait(5.0))
                result = sched._fire_job(due[0])
                self.assertFalse(result["ran"])
                self.assertEqual(result["reason"], "already-running")
            finally:
                release.set()
                thread.join(timeout=5.0)
            # The next occurrence, claimed later, loses the race
            # again — a second, distinct skip, still emitted.
            advanced = _row(store, jid)["next_run_at"]
            self.assertGreater(advanced, nxt)
            due2 = store.poll_due_jobs(now_ms=advanced + 1000)
            self.assertEqual([d["id"] for d in due2], [jid])
            entered2 = threading.Event()
            release2 = threading.Event()

            def on_trigger2(job):
                fired.append(job["id"])
                entered2.set()
                release2.wait(10.0)

            sched.on_trigger = on_trigger2
            thread2 = threading.Thread(
                target=lambda: sched._fire_job(due2[0]), daemon=True
            )
            try:
                thread2.start()
                self.assertTrue(entered2.wait(5.0))
                result = sched._fire_job(due2[0])
                self.assertFalse(result["ran"])
                self.assertEqual(result["reason"], "already-running")
            finally:
                release2.set()
                thread2.join(timeout=5.0)
            self.assertEqual(len(skipped), 2)
            self.assertEqual(self._outcomes(store, jid), [])
            self.assertEqual(fired, [jid, jid])

    def test_fresh_scheduler_records_skip_again(self):
        # The dedupe map is in-memory (like the in-flight guard
        # itself): after a restart the same occurrence's skip is
        # recorded once more — one extra row, never a hidden skip.
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp)
            res = store.create_cron_job("Once", "do it", "once", PAST_ONCE)
            jid = res["id"]
            entered = threading.Event()
            release = threading.Event()

            def on_trigger(job):
                entered.set()
                release.wait(10.0)

            sched1 = self._sched(store, on_trigger)
            due = store.poll_due_jobs()
            self.assertEqual(len(due), 1)
            thread = threading.Thread(
                target=lambda: sched1._fire_job(due[0], manual=True),
                daemon=True,
            )
            try:
                thread.start()
                self.assertTrue(entered.wait(5.0))
                self.assertFalse(sched1._fire_job(due[0])["ran"])
                self.assertEqual(
                    self._outcomes(store, jid),
                    [SKIPPED_ALREADY_RUNNING],
                )
            finally:
                release.set()
                thread.join(timeout=5.0)
            # A new scheduler object — the restart shape — has an
            # empty map, so the same occurrence's skip is recorded
            # again rather than silently dropped.
            entered2 = threading.Event()
            release2 = threading.Event()

            def on_trigger2(job):
                entered2.set()
                release2.wait(10.0)

            sched2 = self._sched(store, on_trigger2)
            due2 = store.poll_due_jobs()
            self.assertEqual([d["id"] for d in due2], [jid])
            thread2 = threading.Thread(
                target=lambda: sched2._fire_job(due2[0], manual=True),
                daemon=True,
            )
            try:
                thread2.start()
                self.assertTrue(entered2.wait(5.0))
                self.assertFalse(sched2._fire_job(due2[0])["ran"])
                self.assertEqual(
                    self._outcomes(store, jid),
                    [SKIPPED_ALREADY_RUNNING, SKIPPED_ALREADY_RUNNING],
                )
            finally:
                release2.set()
                thread2.join(timeout=5.0)


class TestSpendFailureRestoresOccurrence(unittest.TestCase):
    """Run 109 — a spend failure restores the poll claim (limitation (84)).

    OpenClaw never strands an occurrence: its claim, budget check
    and charge share one transaction (``src/cron/store/run-queue.
    worker.ts`` — "The guard, receipt activation, and monotonic
    charge share this transaction"). Elora splits the claim (the
    poll advances ``next_run_at`` / disables a one-shot) from the
    spend (the fire), so a store that raises on the spend used to
    leave the occurrence stranded — the next run had already moved
    on, the budget was intact, and the occurrence never fired.
    Now the scheduler puts the claim back on a spend failure, so
    the next poll re-claims the same occurrence.
    """

    def setUp(self):
        self._schedulers = []

    def tearDown(self):
        for sched in self._schedulers:
            try:
                sched.stop(timeout=2.0)
            except Exception:
                pass

    def _sched(self, store, on_trigger):
        sched = PcCronScheduler(
            store,
            on_trigger,
            poll_interval_sec=60.0,
            now_fn=lambda: datetime.now(),
        )
        self._schedulers.append(sched)
        return sched

    def _interval_job(self, store, max_runs=5):
        res = store.create_cron_job(
            "Ping", "ping", "interval", "1m", max_runs=max_runs
        )
        return res["id"], res["nextRunAt"]

    def test_restore_puts_next_run_back(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp)
            jid, nxt = self._interval_job(store)
            due = store.poll_due_jobs(now_ms=nxt + 1000)
            self.assertEqual(len(due), 1)
            self.assertGreater(_row(store, jid)["next_run_at"], nxt)
            self.assertTrue(store.restore_cron_job_claim(jid, nxt))
            job = _row(store, jid)
            self.assertEqual(job["next_run_at"], nxt)
            self.assertEqual(job["enabled"], 1)
            self.assertEqual(job["run_count"], 0)
            # Already due: a second restore is a no-op.
            self.assertFalse(store.restore_cron_job_claim(jid, nxt))

    def test_restore_reenables_claimed_one_shot(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp)
            res = store.create_cron_job(
                "Once", "do it", "once", PAST_ONCE, max_runs=1
            )
            jid = res["id"]
            due = store.poll_due_jobs()
            self.assertEqual(len(due), 1)
            self.assertEqual(_row(store, jid)["enabled"], 0)
            self.assertTrue(
                store.restore_cron_job_claim(jid, due[0]["next_run_at"])
            )
            job = _row(store, jid)
            self.assertEqual(job["enabled"], 1)
            self.assertEqual(job["next_run_at"], due[0]["next_run_at"])
            self.assertEqual(job["run_count"], 0)
            # Already enabled: a second restore is a no-op.
            self.assertFalse(
                store.restore_cron_job_claim(jid, due[0]["next_run_at"])
            )

    def test_restore_refuses_when_already_due_or_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp)
            jid, nxt = self._interval_job(store)
            # Never claimed: the next run is in the future, but the
            # passed value is that same future time — nothing to put
            # back (the guard only moves the next run backwards).
            self.assertFalse(store.restore_cron_job_claim(jid, nxt))
            self.assertFalse(store.restore_cron_job_claim(jid, None))
            self.assertFalse(store.restore_cron_job_claim(999, nxt))
            self.assertEqual(_row(store, jid)["next_run_at"], nxt)

    def test_spend_failure_restores_next_run_and_refires(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp)
            jid, nxt = self._interval_job(store)
            fired = []
            sched = self._sched(store, lambda j: fired.append(j["id"]))
            due = store.poll_due_jobs(now_ms=nxt + 1000)
            self.assertEqual(len(due), 1)

            orig_spend = store.mark_cron_job_fired

            def _raising_spend(job_id, **kwargs):
                raise RuntimeError("store is broken")

            store.mark_cron_job_fired = _raising_spend
            try:
                result = sched._fire_job(due[0])
            finally:
                store.mark_cron_job_fired = orig_spend
            self.assertFalse(result["ran"])
            self.assertEqual(result["reason"], "budget-spend-failed")
            self.assertEqual(fired, [])
            job = _row(store, jid)
            self.assertEqual(job["run_count"], 0)
            self.assertEqual(job["enabled"], 1)
            # The claim is back: the next run is the claimed time
            # again, not the advanced one.
            self.assertEqual(job["next_run_at"], nxt)
            # And the next poll re-claims the same occurrence, which
            # fires once the store works again.
            due2 = store.poll_due_jobs(now_ms=nxt + 1000)
            self.assertEqual([d["id"] for d in due2], [jid])
            self.assertTrue(sched._fire_job(due2[0])["ran"])
            self.assertEqual(fired, [jid])
            self.assertEqual(_row(store, jid)["run_count"], 1)

    def test_spend_failure_reenables_one_shot_and_refires(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp)
            res = store.create_cron_job(
                "Once", "do it", "once", PAST_ONCE, max_runs=1
            )
            jid = res["id"]
            fired = []
            sched = self._sched(store, lambda j: fired.append(j["id"]))
            due = store.poll_due_jobs()
            self.assertEqual(len(due), 1)
            self.assertEqual(_row(store, jid)["enabled"], 0)

            orig_spend = store.mark_cron_job_fired

            def _raising_spend(job_id, **kwargs):
                raise RuntimeError("store is broken")

            store.mark_cron_job_fired = _raising_spend
            try:
                result = sched._fire_job(due[0])
            finally:
                store.mark_cron_job_fired = orig_spend
            self.assertFalse(result["ran"])
            self.assertEqual(result["reason"], "budget-spend-failed")
            self.assertEqual(fired, [])
            job = _row(store, jid)
            self.assertEqual(job["run_count"], 0)
            # The claim is back: the one-shot is enabled again.
            self.assertEqual(job["enabled"], 1)
            due2 = store.poll_due_jobs()
            self.assertEqual([d["id"] for d in due2], [jid])
            self.assertTrue(sched._fire_job(due2[0])["ran"])
            self.assertEqual(fired, [jid])
            job = _row(store, jid)
            self.assertEqual(job["run_count"], 1)
            self.assertEqual(job["enabled"], 0)

    def test_restore_is_best_effort_without_method(self):
        # A pre-Run-109 store double has no restore method: the
        # refusal stands exactly as before (the occurrence is lost),
        # and nothing raises.
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp)
            jid, nxt = self._interval_job(store)
            fired = []
            sched = self._sched(store, lambda j: fired.append(j["id"]))
            due = store.poll_due_jobs(now_ms=nxt + 1000)
            self.assertEqual(len(due), 1)

            orig_spend = store.mark_cron_job_fired
            def _raising_spend(job_id, **kwargs):
                raise RuntimeError("store is broken")

            store.mark_cron_job_fired = _raising_spend
            store.restore_cron_job_claim = None
            try:
                result = sched._fire_job(due[0])
            finally:
                store.mark_cron_job_fired = orig_spend
                del store.restore_cron_job_claim
            self.assertFalse(result["ran"])
            self.assertEqual(result["reason"], "budget-spend-failed")
            self.assertEqual(fired, [])
            # Old behaviour: the next run stays advanced.
            self.assertGreater(_row(store, jid)["next_run_at"], nxt)

    def test_restore_failure_leaves_refusal_unchanged(self):
        # The restore itself is best-effort: if it fails too, the
        # refusal stands and nothing raises out of _fire_job.
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp)
            jid, nxt = self._interval_job(store)
            fired = []
            sched = self._sched(store, lambda j: fired.append(j["id"]))
            due = store.poll_due_jobs(now_ms=nxt + 1000)
            self.assertEqual(len(due), 1)

            orig_spend = store.mark_cron_job_fired
            orig_restore = getattr(store, "restore_cron_job_claim", None)

            def _raising_spend(job_id, **kwargs):
                raise RuntimeError("store is broken")

            def _raising_restore(job_id, next_run_at_ms):
                raise RuntimeError("store is still broken")

            store.mark_cron_job_fired = _raising_spend
            store.restore_cron_job_claim = _raising_restore
            try:
                result = sched._fire_job(due[0])
            finally:
                store.mark_cron_job_fired = orig_spend
                store.restore_cron_job_claim = orig_restore
            self.assertFalse(result["ran"])
            self.assertEqual(result["reason"], "budget-spend-failed")
            self.assertEqual(fired, [])
            self.assertEqual(_row(store, jid)["run_count"], 0)

    def test_restore_does_not_move_next_run_over_an_earlier_edit(self):
        # The guard only ever moves the next run backwards: a row
        # already edited to an earlier time stays exactly there.
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp)
            jid, nxt = self._interval_job(store)
            fired = []
            sched = self._sched(store, lambda j: fired.append(j["id"]))
            due = store.poll_due_jobs(now_ms=nxt + 1000)
            self.assertEqual(len(due), 1)
            _force_due(store, jid, nxt - 60_000)

            orig_spend = store.mark_cron_job_fired
            def _raising_spend(job_id, **kwargs):
                raise RuntimeError("store is broken")

            store.mark_cron_job_fired = _raising_spend
            try:
                result = sched._fire_job(due[0])
            finally:
                store.mark_cron_job_fired = orig_spend
            self.assertFalse(result["ran"])
            self.assertEqual(result["reason"], "budget-spend-failed")
            self.assertEqual(_row(store, jid)["next_run_at"], nxt - 60_000)

    def test_restore_on_deleted_job_is_a_noop(self):
        # The job is gone between poll and fire and the spend raises:
        # the restore matches no row and nothing raises.
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp)
            jid, nxt = self._interval_job(store)
            fired = []
            sched = self._sched(store, lambda j: fired.append(j["id"]))
            due = store.poll_due_jobs(now_ms=nxt + 1000)
            self.assertEqual(len(due), 1)
            self.assertTrue(store.delete_cron_job(jid))

            orig_spend = store.mark_cron_job_fired
            def _raising_spend(job_id, **kwargs):
                raise RuntimeError("store is broken")

            store.mark_cron_job_fired = _raising_spend
            try:
                result = sched._fire_job(due[0])
            finally:
                store.mark_cron_job_fired = orig_spend
            self.assertFalse(result["ran"])
            self.assertEqual(result["reason"], "budget-spend-failed")
            self.assertEqual(fired, [])


class TestRestoreRefusesLaterEdit(unittest.TestCase):
    """Run 111 — the claim restore is a compare-and-swap
    (Run 109 limitation (86)).

    Run 109's restore put the pre-advance next run back whenever
    the stored value was later than it — including when the owner
    had edited the job to a later next run in the milliseconds
    between the claim and the failed spend. The edit was clobbered:
    the job fired at the claimed time instead of the time the owner
    chose. Now the poll records the value the claim advanced the
    job to (``claimed_next_run_at``) and the restore only undoes
    the claim when the row still holds exactly that value — a later
    edit stands, and the occurrence it superseded stays lost
    instead of firing at a time the owner moved away from.
    OpenClaw never has this shape at all: its claim, budget check
    and charge share one transaction (``src/cron/store/run-queue.
    worker.ts`` — "The guard, receipt activation, and monotonic
    charge share this transaction"), so there is no claim to put
    back and no window for an edit to land in.
    """

    def setUp(self):
        self._schedulers = []

    def tearDown(self):
        for sched in self._schedulers:
            try:
                sched.stop(timeout=2.0)
            except Exception:
                pass

    def _sched(self, store, on_trigger):
        sched = PcCronScheduler(
            store,
            on_trigger,
            poll_interval_sec=60.0,
            now_fn=lambda: datetime.now(),
        )
        self._schedulers.append(sched)
        return sched

    def _interval_job(self, store, max_runs=5):
        res = store.create_cron_job(
            "Ping", "ping", "interval", "1m", max_runs=max_runs
        )
        return res["id"], res["nextRunAt"]

    def test_poll_dict_carries_claimed_next_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp)
            jid, nxt = self._interval_job(store)
            due = store.poll_due_jobs(now_ms=nxt + 1000)
            self.assertEqual(len(due), 1)
            # The dict's next_run_at stays the pre-advance value;
            # claimed_next_run_at is the value the claim left in
            # the row.
            self.assertEqual(due[0]["next_run_at"], nxt)
            self.assertEqual(
                due[0]["claimed_next_run_at"],
                _row(store, jid)["next_run_at"],
            )
            self.assertGreater(due[0]["claimed_next_run_at"], nxt)

    def test_restore_refuses_when_next_run_edited_later(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp)
            jid, nxt = self._interval_job(store)
            due = store.poll_due_jobs(now_ms=nxt + 1000)
            self.assertEqual(len(due), 1)
            claimed = _row(store, jid)["next_run_at"]
            self.assertEqual(due[0]["claimed_next_run_at"], claimed)
            # The owner edits the job to a later next run after
            # the claim: the restore must refuse and the edit
            # must stand.
            later = claimed + 3_600_000
            _set_next_run(store, jid, later)
            self.assertFalse(
                store.restore_cron_job_claim(jid, nxt, claimed)
            )
            self.assertEqual(_row(store, jid)["next_run_at"], later)
            self.assertEqual(_row(store, jid)["enabled"], 1)
            self.assertEqual(_row(store, jid)["run_count"], 0)

    def test_restore_succeeds_when_row_still_holds_claim(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp)
            jid, nxt = self._interval_job(store)
            due = store.poll_due_jobs(now_ms=nxt + 1000)
            self.assertEqual(len(due), 1)
            claimed = _row(store, jid)["next_run_at"]
            self.assertTrue(
                store.restore_cron_job_claim(jid, nxt, claimed)
            )
            self.assertEqual(_row(store, jid)["next_run_at"], nxt)

    def test_restore_without_expected_keeps_old_behaviour(self):
        # Pin: a caller that does not supply the claimed value
        # keeps the old semantics — a later edit IS still pulled
        # back. The guard only applies when the expected value is
        # given; the scheduler always gives it (Run 111), old
        # callers keep working exactly as before.
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp)
            jid, nxt = self._interval_job(store)
            due = store.poll_due_jobs(now_ms=nxt + 1000)
            self.assertEqual(len(due), 1)
            later = _row(store, jid)["next_run_at"] + 3_600_000
            _set_next_run(store, jid, later)
            self.assertTrue(store.restore_cron_job_claim(jid, nxt))
            self.assertEqual(_row(store, jid)["next_run_at"], nxt)

    def test_restore_refuses_when_row_edited_earlier(self):
        # A stored value that no longer matches the claim — here
        # edited to an already-due time — is refused too, and the
        # edit is untouched.
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp)
            jid, nxt = self._interval_job(store)
            due = store.poll_due_jobs(now_ms=nxt + 1000)
            self.assertEqual(len(due), 1)
            claimed = _row(store, jid)["next_run_at"]
            earlier = nxt - 60_000
            _set_next_run(store, jid, earlier)
            self.assertFalse(
                store.restore_cron_job_claim(jid, nxt, claimed)
            )
            self.assertEqual(_row(store, jid)["next_run_at"], earlier)

    def test_one_shot_restore_keeps_edited_time(self):
        # The one-shot branch never writes next_run_at, so a time
        # edit is never clobbered: the job is re-enabled and keeps
        # the edited time (the expected value is ignored there on
        # purpose — the claim's only write was the disable).
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp)
            res = store.create_cron_job(
                "Once", "do it", "once", PAST_ONCE, max_runs=1
            )
            jid = res["id"]
            due = store.poll_due_jobs()
            self.assertEqual(len(due), 1)
            self.assertEqual(_row(store, jid)["enabled"], 0)
            later = due[0]["next_run_at"] + 3_600_000
            _set_next_run(store, jid, later)
            self.assertTrue(
                store.restore_cron_job_claim(
                    jid, due[0]["next_run_at"], due[0]["next_run_at"]
                )
            )
            job = _row(store, jid)
            self.assertEqual(job["enabled"], 1)
            self.assertEqual(job["next_run_at"], later)

    def test_spend_failure_keeps_later_edit(self):
        # The full path: poll claims, the owner edits to a later
        # time, the spend raises — the refusal stands AND the edit
        # stands; the job is not pulled back to the claimed time.
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp)
            jid, nxt = self._interval_job(store)
            fired = []
            sched = self._sched(store, lambda j: fired.append(j["id"]))
            due = store.poll_due_jobs(now_ms=nxt + 1000)
            self.assertEqual(len(due), 1)
            claimed = _row(store, jid)["next_run_at"]
            later = claimed + 3_600_000
            _set_next_run(store, jid, later)

            orig_spend = store.mark_cron_job_fired

            def _raising_spend(job_id, **kwargs):
                raise RuntimeError("store is broken")

            store.mark_cron_job_fired = _raising_spend
            try:
                result = sched._fire_job(due[0])
            finally:
                store.mark_cron_job_fired = orig_spend
            self.assertFalse(result["ran"])
            self.assertEqual(result["reason"], "budget-spend-failed")
            self.assertEqual(fired, [])
            job = _row(store, jid)
            self.assertEqual(job["next_run_at"], later)
            self.assertEqual(job["enabled"], 1)
            self.assertEqual(job["run_count"], 0)

    def test_spend_failure_restores_when_row_unedited(self):
        # Same path, no edit in between: the claim comes back
        # (the Run 109 behaviour, now through the guarded
        # restore), and the next poll re-claims the occurrence.
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp)
            jid, nxt = self._interval_job(store)
            fired = []
            sched = self._sched(store, lambda j: fired.append(j["id"]))
            due = store.poll_due_jobs(now_ms=nxt + 1000)
            self.assertEqual(len(due), 1)
            self.assertEqual(
                due[0]["claimed_next_run_at"],
                _row(store, jid)["next_run_at"],
            )

            orig_spend = store.mark_cron_job_fired

            def _raising_spend(job_id, **kwargs):
                raise RuntimeError("store is broken")

            store.mark_cron_job_fired = _raising_spend
            try:
                result = sched._fire_job(due[0])
            finally:
                store.mark_cron_job_fired = orig_spend
            self.assertFalse(result["ran"])
            self.assertEqual(result["reason"], "budget-spend-failed")
            self.assertEqual(_row(store, jid)["next_run_at"], nxt)
            due2 = store.poll_due_jobs(now_ms=nxt + 1000)
            self.assertEqual([d["id"] for d in due2], [jid])
            self.assertTrue(sched._fire_job(due2[0])["ran"])
            self.assertEqual(fired, [jid])
            self.assertEqual(_row(store, jid)["run_count"], 1)

    def test_spend_failure_restores_with_old_two_arg_store(self):
        # A pre-Run-111 store double whose restore takes only the
        # job id and the pre-advance value still restores: the
        # scheduler falls back to the two-argument call when the
        # three-argument call raises TypeError, so the occurrence
        # is not lost to the new signature.
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp)
            jid, nxt = self._interval_job(store)
            fired = []
            sched = self._sched(store, lambda j: fired.append(j["id"]))
            due = store.poll_due_jobs(now_ms=nxt + 1000)
            self.assertEqual(len(due), 1)

            calls = []
            orig_restore = getattr(
                store, "restore_cron_job_claim", None
            )

            def _old_restore(job_id, next_run_at_ms):
                # Old (pre-Run-111) shape: two arguments, the
                # pre-guard behaviour.
                calls.append((job_id, next_run_at_ms))
                with store._connect() as conn:
                    row = conn.execute(
                        "SELECT next_run_at FROM cron_jobs WHERE id = ?",
                        (int(job_id),),
                    ).fetchone()
                    if row is None or row["next_run_at"] <= next_run_at_ms:
                        return False
                    conn.execute(
                        "UPDATE cron_jobs SET next_run_at = ? WHERE id = ?",
                        (int(next_run_at_ms), int(job_id)),
                    )
                    return True

            orig_spend = store.mark_cron_job_fired

            def _raising_spend(job_id, **kwargs):
                raise RuntimeError("store is broken")

            store.mark_cron_job_fired = _raising_spend
            store.restore_cron_job_claim = _old_restore
            try:
                result = sched._fire_job(due[0])
            finally:
                store.mark_cron_job_fired = orig_spend
                store.restore_cron_job_claim = orig_restore
            self.assertFalse(result["ran"])
            self.assertEqual(result["reason"], "budget-spend-failed")
            self.assertEqual(fired, [])
            # The fallback called the old shape exactly once, with
            # exactly two arguments — and it restored the claim.
            self.assertEqual(calls, [(jid, nxt)])
            self.assertEqual(_row(store, jid)["next_run_at"], nxt)


class TestUpdateMaxRuns(unittest.TestCase):
    def setUp(self):
        self._schedulers = []

    def tearDown(self):
        for sched in self._schedulers:
            try:
                sched.stop(timeout=2.0)
            except Exception:
                pass

    def _sched(self, store, on_trigger):
        sched = PcCronScheduler(
            store,
            on_trigger,
            poll_interval_sec=60.0,
            now_fn=lambda: datetime.now(),
        )
        self._schedulers.append(sched)
        return sched

    def test_set_and_clear_budget(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp)
            res = store.create_cron_job("Water", "drink", "daily", "09:00")
            out = store.update_cron_job(res["id"], max_runs=3)
            self.assertIn("maxRuns", out["changed"])
            self.assertEqual(out["maxRuns"], 3)
            self.assertEqual(out["runCount"], 0)
            self.assertEqual(_row(store, res["id"])["max_runs"], 3)
            out = store.update_cron_job(res["id"], max_runs=None)
            self.assertIn("maxRuns", out["changed"])
            self.assertIsNone(out["maxRuns"])
            self.assertIsNone(_row(store, res["id"])["max_runs"])

    def test_update_refuses_bad_budget_and_leaves_row_untouched(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp)
            res = store.create_cron_job(
                "Water", "drink", "daily", "09:00", max_runs=5
            )
            for bad in (0, 101, "abc", True):
                with self.assertRaises(ValueError, msg=f"max_runs={bad!r}"):
                    store.update_cron_job(res["id"], max_runs=bad)
            self.assertEqual(_row(store, res["id"])["max_runs"], 5)

    def test_update_fires_updated_event_with_max_runs(self):
        events = []
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp, on_event=lambda e, p: events.append((e, p)))
            res = store.create_cron_job("Water", "drink", "daily", "09:00")
            events.clear()
            store.update_cron_job(res["id"], max_runs=4)
        self.assertEqual(len(events), 1)
        event, payload = events[0]
        self.assertEqual(event, CRON_JOB_UPDATED)
        self.assertIn("maxRuns", payload["changed"])
        self.assertEqual(payload["maxRuns"], 4)
        self.assertNotIn("instruction", payload)

    def test_lowering_budget_onto_spent_count_retires_at_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp)
            res = store.create_cron_job(
                "Ping", "ping", "interval", "1m", max_runs=5
            )
            store.mark_cron_job_fired(res["id"])
            store.mark_cron_job_fired(res["id"])
            self.assertEqual(_row(store, res["id"])["run_count"], 2)
            out = store.update_cron_job(res["id"], max_runs=2)
            self.assertIn("maxRuns", out["changed"])
            self.assertIn("enabled", out["changed"])
            job = _row(store, res["id"])
            self.assertEqual(job["max_runs"], 2)
            self.assertEqual(job["enabled"], 0)

    def test_raising_budget_on_an_exhausted_job_resumes_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp)
            res = store.create_cron_job(
                "Ping", "ping", "interval", "1m", max_runs=1
            )
            store.mark_cron_job_fired(res["id"])
            self.assertEqual(_row(store, res["id"])["enabled"], 0)
            out = store.update_cron_job(res["id"], max_runs=3)
            self.assertIn("enabled", out["changed"])
            self.assertEqual(_row(store, res["id"])["enabled"], 1)
            # ...and it fires again: the resumed job is a live job.
            job = store.get_cron_job(res["id"])
            due = store.poll_due_jobs(now_ms=job["next_run_at"] + 1000)
            self.assertEqual([d["id"] for d in due], [res["id"]])
            # Run 106: the poll spends nothing — the fire spends run 2.
            self.assertEqual(_row(store, res["id"])["run_count"], 1)
            fired = []
            sched = self._sched(store, lambda j: fired.append(j["id"]))
            self.assertTrue(sched._fire_job(due[0])["ran"])
            self.assertEqual(fired, [res["id"]])
            self.assertEqual(_row(store, res["id"])["run_count"], 2)

    def test_clearing_budget_on_an_exhausted_job_resumes_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp)
            res = store.create_cron_job(
                "Ping", "ping", "interval", "1m", max_runs=1
            )
            store.mark_cron_job_fired(res["id"])
            out = store.update_cron_job(res["id"], max_runs=None)
            self.assertIn("enabled", out["changed"])
            self.assertEqual(_row(store, res["id"])["enabled"], 1)

    def test_budget_raise_does_not_resume_a_paused_job(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp)
            res = store.create_cron_job(
                "Ping", "ping", "interval", "1m", max_runs=1
            )
            store.toggle_cron_job(res["id"], False)
            self.assertEqual(_row(store, res["id"])["enabled"], 0)
            # The job never ran, so it is paused, not exhausted: a
            # bigger budget must not switch it back on.
            store.update_cron_job(res["id"], max_runs=5)
            self.assertEqual(_row(store, res["id"])["enabled"], 0)

    def test_budget_raise_does_not_resurrect_a_spent_one_shot(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp)
            res = store.create_cron_job(
                "Once", "do it", "once", PAST_ONCE, max_runs=1
            )
            due = store.poll_due_jobs()
            self.assertEqual([d["id"] for d in due], [res["id"]])
            job = _row(store, res["id"])
            self.assertEqual(job["enabled"], 0)
            self.assertEqual(job["run_count"], 0)
            # Run 106: the fire spends the one-shot's only run.
            fired = []
            sched = self._sched(store, lambda j: fired.append(j["id"]))
            self.assertTrue(sched._fire_job(due[0])["ran"])
            self.assertEqual(fired, [res["id"]])
            self.assertEqual(_row(store, res["id"])["run_count"], 1)
            # A bigger budget alone is not a reschedule: the one-shot
            # has no future occurrence, so it stays spent.
            store.update_cron_job(res["id"], max_runs=3)
            self.assertEqual(_row(store, res["id"])["enabled"], 0)

    def test_update_does_not_swallow_a_retry_of_the_final_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp)
            res = store.create_cron_job(
                "Ping", "ping", "interval", "1m", max_runs=1
            )
            jid, nxt = res["id"], res["nextRunAt"]

            def flaky_trigger(job):
                raise TimeoutError("connection timed out")

            sched = self._sched(store, flaky_trigger)
            # The only occurrence fires and spends the budget; it
            # fails transiently, so a retry is pending and the job is
            # enabled again for it (Run 81). Run 106: the spend (and
            # retire) happens in the fire, not the poll — the poll
            # alone leaves the job enabled and unspent.
            due = store.poll_due_jobs(now_ms=nxt + 1000)
            self.assertEqual(len(due), 1)
            self.assertEqual(_row(store, jid)["enabled"], 1)
            self.assertEqual(_row(store, jid)["run_count"], 0)
            first = sched._fire_job(due[0])
            self.assertTrue(first["ran"])
            self.assertFalse(first["ok"])
            job = _row(store, jid)
            self.assertEqual(job["enabled"], 1)
            self.assertIsNotNone(job["retry_at"])
            self.assertEqual(job["run_count"], 1)
            # A title-only edit must not retire the job mid-retry.
            store.update_cron_job(jid, title="Ping louder")
            self.assertEqual(_row(store, jid)["enabled"], 1)
            self.assertEqual(_row(store, jid)["title"], "Ping louder")
            # The retry still fires, and does not spend a second run.
            retry_at = _row(store, jid)["retry_at"]
            due = store.poll_due_jobs(now_ms=retry_at + 1)
            self.assertEqual(len(due), 1)
            self.assertTrue(due[0]["is_retry"])
            self.assertEqual(_row(store, jid)["run_count"], 1)
            # ...and once the retry is spent, the next poll retires it.
            job = store.get_cron_job(jid)
            due = store.poll_due_jobs(now_ms=job["next_run_at"] + 1000)
            self.assertEqual(due, [])
            self.assertEqual(_row(store, jid)["enabled"], 0)

    def test_explicit_enabled_wins_over_budget_retire(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp)
            res = store.create_cron_job(
                "Ping", "ping", "interval", "1m", max_runs=5
            )
            store.mark_cron_job_fired(res["id"])
            store.mark_cron_job_fired(res["id"])
            # Lower the budget onto the count AND explicitly keep it
            # enabled: the explicit flag wins the update...
            store.update_cron_job(res["id"], max_runs=2, enabled=True)
            self.assertEqual(_row(store, res["id"])["enabled"], 1)
            # ...but the poll retires it before any fresh occurrence
            # can fire — the budget is spent, no third run happens.
            job = store.get_cron_job(res["id"])
            due = store.poll_due_jobs(now_ms=job["next_run_at"] + 1000)
            self.assertEqual(due, [])
            self.assertEqual(_row(store, res["id"])["enabled"], 0)
            self.assertEqual(_row(store, res["id"])["run_count"], 2)


if __name__ == "__main__":
    unittest.main()
