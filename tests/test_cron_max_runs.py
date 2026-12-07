"""Tests for Run 105 — cron job ``maxRuns`` (OpenClaw ``maxRuns``).

Covers the budget normalizer, the store's create / poll-claim /
manual-consume / update paths, and the scheduler's manual run after
exhaustion. OpenClaw's contract (local clone
``~/workspace/agent-refs/openclaw``, MIT-licensed,
``src/cron/plugin-command-schedule.ts``): ``maxRuns`` is an integer
1–100, the stored job keeps a run counter, and once the count reaches
the budget the job is exhausted and retired (disabled, no next run).
Elora generalizes the budget from plugin command schedules to every
cron job; the count spends one run per *occurrence claimed* (poll or
manual), never per retry attempt.
"""

import os
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.memory.cron_events import CRON_JOB_UPDATED  # noqa: E402
from src.memory.cron_max_runs import (  # noqa: E402
    MAX_RUNS,
    MIN_RUNS,
    is_exhausted,
    normalize_max_runs,
)
from src.memory.cron_scheduler import PcCronScheduler  # noqa: E402
from src.memory.memory_store import MemoryVectorStore  # noqa: E402

PAST_ONCE = "2020-01-01 00:00"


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
    def _interval_job(self, store, max_runs):
        res = store.create_cron_job(
            "Ping", "ping", "interval", "1m", max_runs=max_runs
        )
        return res["id"], res["nextRunAt"]

    def test_poll_claim_spends_one_run_per_occurrence(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp)
            jid, nxt = self._interval_job(store, 5)
            due = store.poll_due_jobs(now_ms=nxt + 1000)
            self.assertEqual([d["id"] for d in due], [jid])
            self.assertEqual(due[0]["run_count"], 1)
            job = _row(store, jid)
            self.assertEqual(job["run_count"], 1)
            self.assertEqual(job["enabled"], 1)
            self.assertGreater(job["next_run_at"], nxt)

    def test_poll_retires_at_the_last_run_and_never_fires_again(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp)
            jid, nxt = self._interval_job(store, 2)
            # First occurrence: spends run 1, still enabled, next advanced.
            due = store.poll_due_jobs(now_ms=nxt + 1000)
            self.assertEqual(len(due), 1)
            first_next = _row(store, jid)["next_run_at"]
            self.assertGreater(first_next, nxt)
            # Second occurrence: spends run 2 — the last — and retires.
            due = store.poll_due_jobs(now_ms=first_next + 1000)
            self.assertEqual(len(due), 1)
            self.assertEqual(due[0]["run_count"], 2)
            job = _row(store, jid)
            self.assertEqual(job["run_count"], 2)
            self.assertEqual(job["enabled"], 0)
            # The exhausting claim does NOT advance next_run_at onto a
            # dead job: it stays where the first claim left it.
            self.assertEqual(job["next_run_at"], first_next)
            # A third poll far in the future finds nothing to fire.
            due = store.poll_due_jobs(now_ms=first_next + 600_000)
            self.assertEqual(due, [])
            self.assertEqual(_row(store, jid)["run_count"], 2)

    def test_retry_of_the_same_occurrence_does_not_spend_again(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp)
            jid, nxt = self._interval_job(store, 5)
            store.poll_due_jobs(now_ms=nxt + 1000)
            self.assertEqual(_row(store, jid)["run_count"], 1)
            # The occurrence failed transiently: its retry is due a
            # second later, long before the next occurrence.
            store.schedule_retry(jid, 1000, now_ms=nxt + 1000)
            due = store.poll_due_jobs(now_ms=nxt + 2001)
            self.assertEqual(len(due), 1)
            self.assertTrue(due[0]["is_retry"])
            self.assertEqual(due[0]["run_count"], 1)
            self.assertEqual(_row(store, jid)["run_count"], 1)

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
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp)
            res = store.create_cron_job(
                "Once", "do it", "once", PAST_ONCE, max_runs=1
            )
            due = store.poll_due_jobs()
            self.assertEqual([d["id"] for d in due], [res["id"]])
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

    def test_transient_failure_of_the_final_run_still_retries(self):
        # The claim retired the job (its only run is spent) — but the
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
            self.assertEqual(_row(store, jid)["enabled"], 0)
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
            # ...and once the retry is spent, the next poll retires it.
            job = store.get_cron_job(jid)
            due = store.poll_due_jobs(now_ms=job["next_run_at"] + 1000)
            self.assertEqual(due, [])
            self.assertEqual(_row(store, jid)["enabled"], 0)


class TestUpdateMaxRuns(unittest.TestCase):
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
            store.poll_due_jobs()
            job = _row(store, res["id"])
            self.assertEqual(job["enabled"], 0)
            self.assertEqual(job["run_count"], 1)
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
            # The only occurrence fired and spent the budget; it failed
            # transiently, so a retry is pending and the job is enabled
            # again for it (Run 81).
            store.poll_due_jobs(now_ms=nxt + 1000)
            self.assertEqual(_row(store, jid)["enabled"], 0)
            store.schedule_retry(jid, 1000, now_ms=nxt + 1000)
            self.assertEqual(_row(store, jid)["enabled"], 1)
            # A title-only edit must not retire the job mid-retry.
            store.update_cron_job(jid, title="Ping louder")
            self.assertEqual(_row(store, jid)["enabled"], 1)
            self.assertEqual(_row(store, jid)["title"], "Ping louder")
            # The retry still fires, and does not spend a second run.
            due = store.poll_due_jobs(now_ms=nxt + 2001)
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
