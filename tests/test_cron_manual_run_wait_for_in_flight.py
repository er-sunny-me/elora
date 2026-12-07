"""Tests for Run 97 — a queued manual run waits out an in-flight
poll fire instead of dying as ``already-running`` (Run 96
limitation (66)).

OpenClaw only waits and retries on its on-exit path (``runOnExit``
waits for the active run with ``waitForCronJobRun``, then tries once
more); Elora's queued worker does the same for every queued run —
a "run now" the owner explicitly asked for should not die just
because the scheduled occurrence fired a second earlier. The wait is
bounded (``MANUAL_RUN_WAIT_FOR_IN_FLIGHT_SEC``); a fire that
outlasts it still ends honestly as already-running. Run 104
extended the same wait-and-retry to the synchronous ``run_job_now``
path (Run 91 limitation (69) fixed), so a sync "run now" also waits
for the slot, re-validates, and fires — a job paused or deleted
while the run waited is refused by the re-validation after the
wait, and a one-shot the poll just consumed is never re-fired.
"""

import os
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import src.memory.cron_scheduler as cron_sched_mod  # noqa: E402
from src.memory.cron_scheduler import PcCronScheduler  # noqa: E402
from src.memory.memory_store import MemoryVectorStore  # noqa: E402


def _wait_for(predicate, timeout=5.0, interval=0.01):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return predicate()


class TestManualRunWaitsForInFlight(unittest.TestCase):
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

    def _sched(self, store, on_trigger):
        sched = PcCronScheduler(
            store, on_trigger, poll_interval_sec=0.05,
            now_fn=lambda: datetime.now(),
        )
        self._schedulers.append(sched)
        return sched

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

    # --- the race itself ---------------------------------------------

    def test_manual_run_waits_for_poll_fire_then_fires(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = self._store(tmp)
            res = self._due_daily(store)
            release = threading.Event()
            fired = []
            stamps = []

            def trigger(job):
                fired.append(dict(job))
                stamps.append(time.time())
                if len(fired) == 1:
                    release.wait(5.0)

            sched = self._sched(store, trigger)
            sched.start()
            # The poll claims the job and blocks in the trigger.
            self.assertTrue(_wait_for(lambda: len(fired) == 1))
            enqueued = sched.enqueue_job_run(res["id"])
            self.assertTrue(enqueued.get("enqueued"))
            run_id = enqueued["runId"]
            # The worker picked the run up and is waiting for the slot.
            # Run 103: the run stays "queued" while it waits — it is
            # not "running" until the slot is free and it is about to
            # fire — so pickup is observed by the drained queue, not
            # by a status flip.
            self.assertTrue(
                _wait_for(
                    lambda: sched._manual_queue.qsize() == 0
                    and (sched.get_manual_run(run_id) or {}).get("status")
                    == "queued"
                )
            )
            released_at = time.time()
            release.set()
            self.assertIsNotNone(sched.wait_for_manual_run(run_id, timeout_sec=5.0))
            rec = sched.get_manual_run(run_id)
            # Poll fired first, the manual run second — never twice
            # at once, and the manual run fired after the release.
            self.assertEqual(len(fired), 2)
            self.assertNotIn("manual_run", fired[0])
            self.assertTrue(fired[1].get("manual_run"))
            self.assertGreaterEqual(stamps[1], released_at)
            self.assertEqual(
                rec.get("result"),
                {"ok": True, "ran": True, "jobId": res["id"]},
            )
            # Stop the poll loop before the temp dir goes away — a
            # still-alive poll thread would re-query the store and
            # recreate the deleted DB file mid-cleanup.
            sched.stop(timeout=2.0)

    def test_manual_run_times_out_when_poll_fire_never_ends(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = self._store(tmp)
            res = self._due_daily(store)
            release = threading.Event()
            fired = []

            def trigger(job):
                fired.append(dict(job))
                release.wait(10.0)

            sched = self._sched(store, trigger)
            sched.start()
            self.assertTrue(_wait_for(lambda: len(fired) == 1))
            started = time.monotonic()
            with mock.patch.object(
                cron_sched_mod, "MANUAL_RUN_WAIT_FOR_IN_FLIGHT_SEC", 0.3
            ):
                enqueued = sched.enqueue_job_run(res["id"])
                run_id = enqueued["runId"]
                self.assertIsNotNone(
                    sched.wait_for_manual_run(run_id, timeout_sec=5.0)
                )
            elapsed = time.monotonic() - started
            rec = sched.get_manual_run(run_id)
            # Honest already-running, not a second fire — and the wait
            # was the bounded one, not the trigger's 10s block.
            self.assertEqual(rec.get("result", {}).get("reason"), "already-running")
            self.assertFalse(rec.get("result", {}).get("ran"))
            self.assertEqual(len(fired), 1)
            self.assertLess(elapsed, 3.0)
            release.set()
            sched.stop(timeout=2.0)

    def test_manual_run_fires_immediately_when_nothing_in_flight(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = self._store(tmp)
            res = self._due_daily(store)
            fired = []

            def trigger(job):
                fired.append(dict(job))

            sched = self._sched(store, trigger)
            started = time.monotonic()
            enqueued = sched.enqueue_job_run(res["id"])
            run_id = enqueued["runId"]
            self.assertIsNotNone(sched.wait_for_manual_run(run_id, timeout_sec=5.0))
            elapsed = time.monotonic() - started
            rec = sched.get_manual_run(run_id)
            self.assertEqual(
                rec.get("result"),
                {"ok": True, "ran": True, "jobId": res["id"]},
            )
            self.assertEqual(len(fired), 1)
            self.assertLess(elapsed, 1.0)

    # --- re-validation after the wait --------------------------------

    def test_disabled_during_wait_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = self._store(tmp)
            res = self._due_daily(store)
            release = threading.Event()
            fired = []

            def trigger(job):
                fired.append(dict(job))
                if len(fired) == 1:
                    release.wait(5.0)

            sched = self._sched(store, trigger)
            sched.start()
            self.assertTrue(_wait_for(lambda: len(fired) == 1))
            enqueued = sched.enqueue_job_run(res["id"])
            run_id = enqueued["runId"]
            # Run 103: pickup is the drained queue + a still-"queued"
            # record — the run is not "running" until it is about to
            # fire, so the status flip can no longer signal pickup.
            self.assertTrue(
                _wait_for(
                    lambda: sched._manual_queue.qsize() == 0
                    and (sched.get_manual_run(run_id) or {}).get("status")
                    == "queued"
                )
            )
            # The owner pauses the job while the run waits for the slot.
            store.update_cron_job(res["id"], enabled=False)
            release.set()
            self.assertIsNotNone(sched.wait_for_manual_run(run_id, timeout_sec=5.0))
            rec = sched.get_manual_run(run_id)
            self.assertEqual(rec.get("result", {}).get("reason"), "disabled")
            self.assertFalse(rec.get("result", {}).get("ran"))
            self.assertEqual(len(fired), 1)
            sched.stop(timeout=2.0)

    def test_deleted_during_wait_is_not_found(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = self._store(tmp)
            res = self._due_daily(store)
            release = threading.Event()
            fired = []

            def trigger(job):
                fired.append(dict(job))
                if len(fired) == 1:
                    release.wait(5.0)

            sched = self._sched(store, trigger)
            sched.start()
            self.assertTrue(_wait_for(lambda: len(fired) == 1))
            enqueued = sched.enqueue_job_run(res["id"])
            run_id = enqueued["runId"]
            # Run 103: pickup is the drained queue + a still-"queued"
            # record (see the disabled-during-wait test above).
            self.assertTrue(
                _wait_for(
                    lambda: sched._manual_queue.qsize() == 0
                    and (sched.get_manual_run(run_id) or {}).get("status")
                    == "queued"
                )
            )
            store.delete_cron_job(res["id"])
            release.set()
            self.assertIsNotNone(sched.wait_for_manual_run(run_id, timeout_sec=5.0))
            rec = sched.get_manual_run(run_id)
            self.assertEqual(rec.get("result", {}).get("reason"), "not_found")
            self.assertFalse(rec.get("result", {}).get("ran"))
            self.assertEqual(len(fired), 1)
            sched.stop(timeout=2.0)

    # --- the sync path waits too (Run 104, limitation (69) fixed) ---

    def test_sync_run_now_waits_for_poll_fire_then_fires(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = self._store(tmp)
            res = self._due_daily(store)
            release = threading.Event()
            fired = []
            stamps = []

            def trigger(job):
                fired.append(dict(job))
                stamps.append(time.time())
                if len(fired) == 1:
                    release.wait(5.0)

            sched = self._sched(store, trigger)
            sched.start()
            # The poll claims the job and blocks in the trigger.
            self.assertTrue(_wait_for(lambda: len(fired) == 1))
            result = {}

            def call_sync():
                result["res"] = sched.run_job_now(res["id"])

            sync = threading.Thread(target=call_sync, daemon=True)
            sync.start()
            # Still waiting — no refusal, no second fire yet.
            time.sleep(0.3)
            self.assertTrue(sync.is_alive())
            self.assertEqual(len(fired), 1)
            released_at = time.time()
            release.set()
            sync.join(timeout=5.0)
            self.assertFalse(sync.is_alive())
            # Poll fired first, the manual run second — never twice
            # at once, and the manual run fired after the release.
            self.assertEqual(len(fired), 2)
            self.assertNotIn("manual_run", fired[0])
            self.assertTrue(fired[1].get("manual_run"))
            self.assertGreaterEqual(stamps[1], released_at)
            self.assertEqual(
                result["res"],
                {"ok": True, "ran": True, "jobId": res["id"]},
            )
            sched.stop(timeout=2.0)

    def test_sync_run_now_times_out_when_poll_fire_never_ends(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = self._store(tmp)
            res = self._due_daily(store)
            release = threading.Event()
            fired = []

            def trigger(job):
                fired.append(dict(job))
                release.wait(10.0)

            sched = self._sched(store, trigger)
            sched.start()
            self.assertTrue(_wait_for(lambda: len(fired) == 1))
            started = time.monotonic()
            with mock.patch.object(
                cron_sched_mod, "MANUAL_RUN_WAIT_FOR_IN_FLIGHT_SEC", 0.3
            ):
                result = sched.run_job_now(res["id"])
            elapsed = time.monotonic() - started
            # Honest already-running, not a second fire — and the wait
            # was the bounded one, not the trigger's 10s block.
            self.assertEqual(
                result,
                {"ok": True, "ran": False, "reason": "already-running",
                 "jobId": res["id"]},
            )
            self.assertEqual(len(fired), 1)
            self.assertLess(elapsed, 3.0)
            release.set()
            sched.stop(timeout=2.0)

    def test_sync_run_now_disabled_during_wait_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = self._store(tmp)
            res = self._due_daily(store)
            release = threading.Event()
            fired = []

            def trigger(job):
                fired.append(dict(job))
                if len(fired) == 1:
                    release.wait(5.0)

            sched = self._sched(store, trigger)
            sched.start()
            self.assertTrue(_wait_for(lambda: len(fired) == 1))
            result = {}

            def call_sync():
                result["res"] = sched.run_job_now(res["id"])

            sync = threading.Thread(target=call_sync, daemon=True)
            sync.start()
            time.sleep(0.3)
            self.assertTrue(sync.is_alive())
            # The owner pauses the job while the run waits for the slot.
            store.update_cron_job(res["id"], enabled=False)
            release.set()
            sync.join(timeout=5.0)
            self.assertFalse(sync.is_alive())
            self.assertEqual(
                result["res"],
                {"ok": True, "ran": False, "reason": "disabled",
                 "jobId": res["id"]},
            )
            self.assertEqual(len(fired), 1)
            sched.stop(timeout=2.0)

    def test_sync_run_now_deleted_during_wait_is_not_found(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = self._store(tmp)
            res = self._due_daily(store)
            release = threading.Event()
            fired = []

            def trigger(job):
                fired.append(dict(job))
                if len(fired) == 1:
                    release.wait(5.0)

            sched = self._sched(store, trigger)
            sched.start()
            self.assertTrue(_wait_for(lambda: len(fired) == 1))
            result = {}

            def call_sync():
                result["res"] = sched.run_job_now(res["id"])

            sync = threading.Thread(target=call_sync, daemon=True)
            sync.start()
            time.sleep(0.3)
            self.assertTrue(sync.is_alive())
            store.delete_cron_job(res["id"])
            release.set()
            sync.join(timeout=5.0)
            self.assertFalse(sync.is_alive())
            self.assertEqual(
                result["res"],
                {"ok": False, "ran": False, "reason": "not_found",
                 "jobId": res["id"]},
            )
            self.assertEqual(len(fired), 1)
            sched.stop(timeout=2.0)

    def test_sync_run_now_one_shot_consumed_by_poll_is_not_refired(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = self._store(tmp)
            res = store.create_cron_job("Once", "do it", "once", "2020-01-01 00:00")
            release = threading.Event()
            fired = []

            def trigger(job):
                fired.append(dict(job))
                if len(fired) == 1:
                    release.wait(5.0)

            sched = self._sched(store, trigger)
            sched.start()
            self.assertTrue(_wait_for(lambda: len(fired) == 1))
            # The poll already disabled the one-shot when it claimed
            # it, so the first check refuses the sync run as disabled
            # at once — the same occurrence never runs twice, and the
            # call never even reaches the wait.
            result = sched.run_job_now(res["id"])
            self.assertEqual(
                result,
                {"ok": True, "ran": False, "reason": "disabled",
                 "jobId": res["id"]},
            )
            self.assertEqual(len(fired), 1)
            release.set()
            sched.stop(timeout=2.0)

    # --- the wait primitive itself ------------------------------------

    def test_wait_for_job_free_unit(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = self._store(tmp)
            sched = self._sched(store, lambda job: None)
            # Free slot: returns at once.
            self.assertTrue(sched._wait_for_job_free(7, 1.0))
            # Claimed slot: times out, then frees.
            self.assertTrue(sched._mark_running(7))
            self.assertFalse(sched._mark_running(7))
            self.assertFalse(sched._wait_for_job_free(7, 0.2))
            # Another job's slot is unaffected.
            self.assertTrue(sched._wait_for_job_free(8, 0.2))
            sched._unmark_running(7)
            self.assertTrue(sched._wait_for_job_free(7, 1.0))
            # Unmarking an unclaimed job is a no-op, never an error.
            sched._unmark_running(7)
            # Garbage timeout means "do not wait": busy -> False.
            self.assertTrue(sched._mark_running(7))
            self.assertFalse(sched._wait_for_job_free(7, "junk"))
            self.assertFalse(sched._wait_for_job_free(7, -1))
            sched._unmark_running(7)
            self.assertTrue(sched._wait_for_job_free(7, "junk"))

    def test_wait_wakes_promptly_when_fire_finishes(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = self._store(tmp)
            sched = self._sched(store, lambda job: None)
            self.assertTrue(sched._mark_running(9))

            def finish():
                time.sleep(0.1)
                sched._unmark_running(9)

            threading.Thread(target=finish, daemon=True).start()
            started = time.monotonic()
            self.assertTrue(sched._wait_for_job_free(9, 5.0))
            self.assertLess(time.monotonic() - started, 2.0)


if __name__ == "__main__":
    unittest.main()
