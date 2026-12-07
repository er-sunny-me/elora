"""Tests for Run 93 — per-job manual run queue (OpenClaw
``inspectManualRunPreflight`` refuses ``already-running``; Elora
queues instead).

A repeat manual run of a job that is already firing is admitted and
waits in the queue behind the running one — the serial worker fires
it when the first finishes, never twice at once. The queue is bounded
per job (MAX_QUEUED_MANUAL_RUNS_PER_JOB waiting runs; the running one
does not count): past the cap the enqueue is refused with reason
``"queue-full"`` and no record is created. The HTTP handler and the
agent-tool dispatch are not tested here — the backend cannot be
constructed on this Linux box without PortAudio (Run 87 limitation
(51) class) — they are code-reviewed, like Runs 88–92.
"""

import os
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.memory.cron_scheduler import (  # noqa: E402
    MAX_QUEUED_MANUAL_RUNS_PER_JOB,
    PcCronScheduler,
)
from src.memory.memory_store import MemoryVectorStore  # noqa: E402

PAST_ONCE = "2020-01-01 00:00"


def _wait_for(predicate, timeout=5.0, interval=0.01):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return predicate()


class TestPerJobManualRunQueue(unittest.TestCase):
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

    def _blocking_trigger(self, fired, release):
        """Block only the first fire; later fires run straight through."""

        def trigger(job):
            fired.append(job)
            if len(fired) == 1:
                release.wait(5.0)

        return trigger

    # --- queueing instead of refusing ---------------------------------

    def test_repeat_runs_queue_behind_firing_run_and_fire_in_order(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = self._store(tmp)
            res = self._due_daily(store)
            release = threading.Event()
            fired = []
            stamps = []

            def trigger(job):
                fired.append(job)
                stamps.append(time.time())
                if len(fired) == 1:
                    release.wait(5.0)
                time.sleep(0.05)

            sched = self._sched(store, trigger)
            first = sched.enqueue_job_run(res["id"])
            self.assertTrue(
                _wait_for(
                    lambda: (sched.get_manual_run(first["runId"]) or {}).get("status")
                    == "running"
                )
            )
            second = sched.enqueue_job_run(res["id"])
            third = sched.enqueue_job_run(res["id"])
            self.assertTrue(second.get("enqueued"))
            self.assertTrue(third.get("enqueued"))
            self.assertEqual(len({first["runId"], second["runId"], third["runId"]}), 3)
            self.assertEqual(len(sched._manual_runs), 3)
            release.set()
            for run in (first, second, third):
                result = sched.wait_for_manual_run(run["runId"], timeout_sec=5.0)
                self.assertEqual(result, {"ok": True, "ran": True, "jobId": res["id"]})
            self.assertEqual(len(fired), 3)
            # Serial worker: fires happen in admission order.
            self.assertEqual(stamps, sorted(stamps))
            self.assertEqual(len(set(stamps)), 3)

    def test_oneshot_queued_behind_is_disabled_not_fired_twice(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = self._store(tmp)
            # A blocking job holds the worker, so both one-shot
            # enqueues land while the one-shot is still enabled —
            # the one-shot is consumed only when its first fire
            # starts (inside _fire_job), so admitting the second
            # while the first is mid-fire would already refuse it.
            blocker = self._due_daily(store, title="Blocker job")
            res = store.create_cron_job("Once job", "do it", "once", PAST_ONCE)
            release = threading.Event()
            fired = []

            def trigger(job):
                fired.append(job)
                if job["id"] == blocker["id"]:
                    release.wait(5.0)

            sched = self._sched(store, trigger)
            block_run = sched.enqueue_job_run(blocker["id"])
            self.assertTrue(
                _wait_for(
                    lambda: (sched.get_manual_run(block_run["runId"]) or {}).get("status")
                    == "running"
                )
            )
            first = sched.enqueue_job_run(res["id"])
            second = sched.enqueue_job_run(res["id"])
            self.assertTrue(first.get("enqueued"))
            self.assertTrue(second.get("enqueued"))
            # The one-shot is consumed by the first fire, so the
            # queued repeat hits the fire-time re-validation and
            # reports disabled instead of firing a spent job twice.
            release.set()
            self.assertEqual(
                sched.wait_for_manual_run(block_run["runId"], timeout_sec=5.0),
                {"ok": True, "ran": True, "jobId": blocker["id"]},
            )
            self.assertEqual(
                sched.wait_for_manual_run(first["runId"], timeout_sec=5.0),
                {"ok": True, "ran": True, "jobId": res["id"]},
            )
            self.assertEqual(
                sched.wait_for_manual_run(second["runId"], timeout_sec=5.0),
                {"ok": True, "ran": False, "reason": "disabled", "jobId": res["id"]},
            )
            self.assertEqual(
                [j["id"] for j in fired], [blocker["id"], res["id"]]
            )

    def test_wait_on_second_run_returns_second_result_not_first(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = self._store(tmp)
            res = self._due_daily(store)
            release = threading.Event()
            fired = []

            def trigger(job):
                fired.append(job)
                if len(fired) == 1:
                    release.wait(5.0)
                    raise ConnectionError("fetch failed")
                # Second run succeeds.

            sched = self._sched(store, trigger)
            first = sched.enqueue_job_run(res["id"])
            self.assertTrue(
                _wait_for(
                    lambda: (sched.get_manual_run(first["runId"]) or {}).get("status")
                    == "running"
                )
            )
            second = sched.enqueue_job_run(res["id"])
            self.assertTrue(second.get("enqueued"))
            release.set()
            first_result = sched.wait_for_manual_run(first["runId"], timeout_sec=5.0)
            self.assertEqual(first_result["ran"], True)
            self.assertEqual(first_result["reason"], "network")
            second_result = sched.wait_for_manual_run(second["runId"], timeout_sec=5.0)
            self.assertEqual(second_result, {"ok": True, "ran": True, "jobId": res["id"]})
            self.assertEqual(len(fired), 2)

    # --- the per-job cap ----------------------------------------------

    def test_cap_admits_three_waiting_fourth_is_queue_full(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = self._store(tmp)
            res = self._due_daily(store)
            release = threading.Event()
            fired = []
            sched = self._sched(store, self._blocking_trigger(fired, release))
            first = sched.enqueue_job_run(res["id"])
            self.assertTrue(
                _wait_for(
                    lambda: (sched.get_manual_run(first["runId"]) or {}).get("status")
                    == "running"
                )
            )
            waiting = [
                sched.enqueue_job_run(res["id"])
                for _ in range(MAX_QUEUED_MANUAL_RUNS_PER_JOB)
            ]
            for got in waiting:
                self.assertTrue(got.get("enqueued"))
            self.assertEqual(len(sched._manual_runs), 1 + MAX_QUEUED_MANUAL_RUNS_PER_JOB)
            # One more: refused, no record, queue untouched. Run 94:
            # the refusal also carries how many runs are waiting.
            before = len(sched._manual_runs)
            refused = sched.enqueue_job_run(res["id"])
            self.assertEqual(
                refused,
                {
                    "ok": True,
                    "ran": False,
                    "reason": "queue-full",
                    "jobId": res["id"],
                    "queuedCount": MAX_QUEUED_MANUAL_RUNS_PER_JOB,
                },
            )
            self.assertEqual(len(sched._manual_runs), before)
            self.assertEqual(len(store.list_manual_runs(100)), before)
            release.set()
            for got in [first] + waiting:
                result = sched.wait_for_manual_run(got["runId"], timeout_sec=5.0)
                self.assertEqual(result, {"ok": True, "ran": True, "jobId": res["id"]})
            self.assertEqual(len(fired), 1 + MAX_QUEUED_MANUAL_RUNS_PER_JOB)

    def test_cap_is_per_job_not_global(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = self._store(tmp)
            first_job = self._due_daily(store, title="First job")
            second_job = self._due_daily(store, title="Second job")
            release = threading.Event()
            fired = []
            sched = self._sched(store, self._blocking_trigger(fired, release))
            first = sched.enqueue_job_run(first_job["id"])
            self.assertTrue(
                _wait_for(
                    lambda: (sched.get_manual_run(first["runId"]) or {}).get("status")
                    == "running"
                )
            )
            for _ in range(MAX_QUEUED_MANUAL_RUNS_PER_JOB):
                got = sched.enqueue_job_run(first_job["id"])
                self.assertTrue(got.get("enqueued"))
            self.assertEqual(
                sched.enqueue_job_run(first_job["id"])["reason"], "queue-full"
            )
            # A full queue for one job never blocks another job.
            other = sched.enqueue_job_run(second_job["id"])
            self.assertTrue(other.get("enqueued"))
            release.set()
            self.assertEqual(
                sched.wait_for_manual_run(other["runId"], timeout_sec=5.0),
                {"ok": True, "ran": True, "jobId": second_job["id"]},
            )

    def test_cap_resets_after_the_queue_drains(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = self._store(tmp)
            res = self._due_daily(store)
            release = threading.Event()
            fired = []
            sched = self._sched(store, self._blocking_trigger(fired, release))
            first = sched.enqueue_job_run(res["id"])
            self.assertTrue(
                _wait_for(
                    lambda: (sched.get_manual_run(first["runId"]) or {}).get("status")
                    == "running"
                )
            )
            waiting = [
                sched.enqueue_job_run(res["id"])
                for _ in range(MAX_QUEUED_MANUAL_RUNS_PER_JOB)
            ]
            self.assertEqual(
                sched.enqueue_job_run(res["id"])["reason"], "queue-full"
            )
            release.set()
            for got in [first] + waiting:
                sched.wait_for_manual_run(got["runId"], timeout_sec=5.0)
            self.assertEqual(len(fired), 1 + MAX_QUEUED_MANUAL_RUNS_PER_JOB)
            # The queue is empty again: a fresh enqueue is admitted.
            fresh = sched.enqueue_job_run(res["id"])
            self.assertTrue(fresh.get("enqueued"))
            self.assertEqual(
                sched.wait_for_manual_run(fresh["runId"], timeout_sec=5.0),
                {"ok": True, "ran": True, "jobId": res["id"]},
            )

    def test_racing_enqueues_never_exceed_the_cap(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = self._store(tmp)
            res = self._due_daily(store)
            release = threading.Event()
            fired = []
            sched = self._sched(store, self._blocking_trigger(fired, release))
            first = sched.enqueue_job_run(res["id"])
            self.assertTrue(
                _wait_for(
                    lambda: (sched.get_manual_run(first["runId"]) or {}).get("status")
                    == "running"
                )
            )
            results = []
            barrier = threading.Barrier(6)

            def enqueue_once():
                barrier.wait(timeout=5.0)
                results.append(sched.enqueue_job_run(res["id"]))

            threads = [threading.Thread(target=enqueue_once) for _ in range(6)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=10.0)
            admitted = [r for r in results if r.get("enqueued")]
            refused = [r for r in results if r.get("reason") == "queue-full"]
            # The cap check and the admission share one lock, so the
            # six racing enqueues admit exactly the cap, no more.
            self.assertEqual(len(admitted), MAX_QUEUED_MANUAL_RUNS_PER_JOB)
            self.assertEqual(len(refused), 6 - MAX_QUEUED_MANUAL_RUNS_PER_JOB)
            self.assertEqual(len(sched._manual_runs), 1 + MAX_QUEUED_MANUAL_RUNS_PER_JOB)
            release.set()
            for got in [first] + admitted:
                sched.wait_for_manual_run(got["runId"], timeout_sec=5.0)
            self.assertEqual(len(fired), 1 + MAX_QUEUED_MANUAL_RUNS_PER_JOB)

    # --- preflight still refuses, persistence still holds --------------

    def test_disabled_and_missing_still_refused_with_full_queue(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = self._store(tmp)
            res = self._due_daily(store)
            release = threading.Event()
            fired = []
            sched = self._sched(store, self._blocking_trigger(fired, release))
            first = sched.enqueue_job_run(res["id"])
            self.assertTrue(
                _wait_for(
                    lambda: (sched.get_manual_run(first["runId"]) or {}).get("status")
                    == "running"
                )
            )
            for _ in range(MAX_QUEUED_MANUAL_RUNS_PER_JOB):
                self.assertTrue(sched.enqueue_job_run(res["id"]).get("enqueued"))
            # The cap is full for this job — but a paused job is still
            # refused as disabled (not queue-full), and a missing job
            # as not_found; the preflight runs before the cap check.
            paused = self._due_daily(store, title="Paused job")
            store.toggle_cron_job(paused["id"], False)
            self.assertEqual(
                sched.enqueue_job_run(paused["id"])["reason"], "disabled"
            )
            self.assertEqual(
                sched.enqueue_job_run(99999)["reason"], "not_found"
            )
            release.set()
            sched.wait_for_manual_run(first["runId"], timeout_sec=5.0)

    def test_queued_behind_run_is_persisted_at_admission(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = self._store(tmp)
            res = self._due_daily(store)
            release = threading.Event()
            fired = []
            sched = self._sched(store, self._blocking_trigger(fired, release))
            first = sched.enqueue_job_run(res["id"])
            self.assertTrue(
                _wait_for(
                    lambda: (sched.get_manual_run(first["runId"]) or {}).get("status")
                    == "running"
                )
            )
            second = sched.enqueue_job_run(res["id"])
            self.assertTrue(second.get("enqueued"))
            # Run 92 durability: the queued repeat is already a row
            # in the store before it ever fires.
            row = store.get_manual_run(second["runId"])
            self.assertIsNotNone(row)
            self.assertEqual(row["status"], "queued")
            self.assertEqual(row["jobId"], res["id"])
            self.assertIsNone(row["result"])
            release.set()
            self.assertEqual(
                sched.wait_for_manual_run(second["runId"], timeout_sec=5.0),
                {"ok": True, "ran": True, "jobId": res["id"]},
            )
            row = store.get_manual_run(second["runId"])
            self.assertEqual(row["status"], "done")


if __name__ == "__main__":
    unittest.main()
