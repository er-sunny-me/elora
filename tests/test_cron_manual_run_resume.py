"""Tests for Run 99 — restart-resilient manual cron run queue
(OpenClaw run-recovery model: receipts keep their occurrence across
a restart, startup owns recovery).

Covers the scheduler's resume step in recover_manual_runs(): a queued
run that never started and is still fresh (queued within
MANUAL_RUN_RESUME_FRESH_MS) is put back on the worker queue and fires
after the restart instead of being interrupted; a stale queued run, a
run that was already firing, and a run whose job vanished or was
paused during the downtime settle honestly instead. The HTTP handler
and the agent-tool dispatch are not tested here — the backend cannot
be constructed on this Linux box without PortAudio (Run 87
limitation (51) class) — they are code-reviewed, like Runs 88–98.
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
    MANUAL_RUN_RESUME_FRESH_MS,
    PcCronScheduler,
)
from src.memory.memory_store import MemoryVectorStore  # noqa: E402

PAST_ONCE = "2020-01-01 00:00"


def _now_ms():
    return int(time.time() * 1000)


def _wait_for(predicate, timeout=5.0, interval=0.01):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return predicate()


class TestManualRunResume(unittest.TestCase):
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

    def _sched(self, store, on_trigger, now=None):
        sched = PcCronScheduler(
            store,
            on_trigger,
            poll_interval_sec=0.05,
            now_fn=lambda: now or datetime.now(),
        )
        self._schedulers.append(sched)
        return sched

    def _job(self, store, title="Daily job"):
        # Daily 23:59 is never top-of-hour, so no stagger moves it;
        # next_run_at stays in the future, so the poll loop never
        # fires it — only the resumed manual run does.
        return store.create_cron_job(title, "do it", "daily", "23:59")

    def _seed_queued(self, store, run_id, job_id, age_ms):
        store.save_manual_run(run_id, job_id, _now_ms() - age_ms)

    def _blocking_trigger(self):
        """A trigger that blocks until the test releases it.

        Lets the test assert queue state right after recovery —
        without it the worker could fire the run before the assert
        runs and the status would already be running/done.
        Returns (fired, release, trigger).
        """
        fired = []
        release = threading.Event()

        def trigger(job):
            fired.append(job["id"])
            release.wait(5.0)

        return fired, release, trigger

    # --- the resume itself -------------------------------------------

    def test_fresh_queued_run_resumes_and_fires(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = self._store(tmp)
            job = self._job(store)
            self._seed_queued(store, "cron-run-fresh", job["id"], 60_000)
            fired, release, trigger = self._blocking_trigger()
            sched = self._sched(store, trigger)
            recovered = sched.recover_manual_runs()
            self.assertEqual(recovered["resumed"], 1)
            self.assertEqual(recovered["interrupted"], 0)
            self.assertEqual(recovered["loaded"], 0)
            # The run is queued again, with its original timestamp,
            # and the worker fires it — the restart was a hiccup.
            # (The worker may already have claimed it by the time
            # this reads, so queued-or-running is the assertion —
            # never interrupted, never done yet.)
            record = sched.get_manual_run("cron-run-fresh")
            self.assertIn(record["status"], ("queued", "running"))
            self.assertLess(abs(record["createdAtMs"] - (_now_ms() - 60_000)), 5_000)
            release.set()
            result = sched.wait_for_manual_run("cron-run-fresh", timeout_sec=5.0)
            self.assertEqual(result, {"ok": True, "ran": True, "jobId": job["id"]})
            self.assertEqual(fired, [job["id"]])
            self.assertEqual(store.get_manual_run("cron-run-fresh")["status"], "done")

    def test_stale_queued_run_is_interrupted_not_resumed(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = self._store(tmp)
            job = self._job(store)
            self._seed_queued(
                store, "cron-run-stale", job["id"], MANUAL_RUN_RESUME_FRESH_MS + 60_000
            )
            sched = self._sched(store, lambda j: None)
            recovered = sched.recover_manual_runs()
            self.assertEqual(recovered["resumed"], 0)
            self.assertEqual(recovered["interrupted"], 1)
            stored = store.get_manual_run("cron-run-stale")
            self.assertEqual(stored["status"], "interrupted")
            self.assertEqual(
                stored["result"],
                {"ok": False, "ran": False, "reason": "interrupted", "jobId": job["id"]},
            )
            # A "run now" from hours ago must never fire late — the
            # wait returns the honest interrupted result, not a fire.
            self.assertEqual(
                sched.wait_for_manual_run("cron-run-stale", timeout_sec=0.2),
                {"ok": False, "ran": False, "reason": "interrupted", "jobId": job["id"]},
            )

    def test_running_run_is_interrupted_even_when_fresh(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = self._store(tmp)
            job = self._job(store)
            # Firing 60s ago, when the process died: it may have
            # partly executed, so it is never re-fired.
            store.save_manual_run("cron-run-firing", job["id"], _now_ms() - 60_000)
            store.update_manual_run("cron-run-firing", "running")
            sched = self._sched(store, lambda j: None)
            recovered = sched.recover_manual_runs()
            self.assertEqual(recovered["resumed"], 0)
            self.assertEqual(recovered["interrupted"], 1)
            self.assertEqual(
                store.get_manual_run("cron-run-firing")["status"], "interrupted"
            )

    def test_resume_boundary_is_the_freshness_window(self):
        # Just inside the window resumes; just outside does not.
        # (The two seeds differ by 2s around the boundary, so the
        # wall-clock between them cannot flip the verdict.)
        with tempfile.TemporaryDirectory() as tmp:
            store = self._store(tmp)
            job = self._job(store)
            self._seed_queued(
                store, "cron-run-inside", job["id"], MANUAL_RUN_RESUME_FRESH_MS - 1_000
            )
            self._seed_queued(
                store, "cron-run-outside", job["id"], MANUAL_RUN_RESUME_FRESH_MS + 1_000
            )
            fired, release, trigger = self._blocking_trigger()
            sched = self._sched(store, trigger)
            recovered = sched.recover_manual_runs()
            self.assertEqual(recovered["resumed"], 1)
            self.assertEqual(recovered["interrupted"], 1)
            # The inside run is back in the queue (or already
            # claimed by the worker — never interrupted); the
            # outside one is honestly interrupted in the store.
            self.assertIn(
                sched.get_manual_run("cron-run-inside")["status"],
                ("queued", "running"),
            )
            self.assertEqual(
                store.get_manual_run("cron-run-outside")["status"], "interrupted"
            )
            # Drain the resumed run so the worker thread ends cleanly.
            release.set()
            result = sched.wait_for_manual_run("cron-run-inside", timeout_sec=5.0)
            self.assertEqual(result, {"ok": True, "ran": True, "jobId": job["id"]})

    # --- re-validation at fire time (Run 97) still applies -----------

    def test_resumed_run_for_deleted_job_settles_not_found(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = self._store(tmp)
            job = self._job(store)
            self._seed_queued(store, "cron-run-gone", job["id"], 60_000)
            self.assertTrue(store.delete_cron_job(job["id"]))
            fired = []
            sched = self._sched(store, lambda j: fired.append(j["id"]))
            recovered = sched.recover_manual_runs()
            self.assertEqual(recovered["resumed"], 1)
            result = sched.wait_for_manual_run("cron-run-gone", timeout_sec=5.0)
            self.assertEqual(
                result, {"ok": False, "ran": False, "reason": "not_found", "jobId": job["id"]}
            )
            self.assertEqual(fired, [])

    def test_resumed_run_for_disabled_job_settles_disabled(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = self._store(tmp)
            job = self._job(store)
            self._seed_queued(store, "cron-run-paused", job["id"], 60_000)
            self.assertTrue(store.toggle_cron_job(job["id"], False))
            fired = []
            sched = self._sched(store, lambda j: fired.append(j["id"]))
            recovered = sched.recover_manual_runs()
            self.assertEqual(recovered["resumed"], 1)
            result = sched.wait_for_manual_run("cron-run-paused", timeout_sec=5.0)
            self.assertEqual(
                result, {"ok": True, "ran": False, "reason": "disabled", "jobId": job["id"]}
            )
            self.assertEqual(fired, [])

    # --- queue order, positions, idempotency, boot path --------------

    def test_resume_preserves_queue_order_and_positions(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = self._store(tmp)
            job = self._job(store)
            self._seed_queued(store, "cron-run-first", job["id"], 120_000)
            self._seed_queued(store, "cron-run-second", job["id"], 60_000)
            order = []
            release = threading.Event()

            def trigger(job):
                order.append(job["id"])
                release.wait(5.0)

            sched = self._sched(store, trigger)
            recovered = sched.recover_manual_runs()
            self.assertEqual(recovered["resumed"], 2)
            # The queue summary shows both again, in original order
            # — the dashboard badge does not go blank after restart.
            # The worker claims the first run as soon as it is put,
            # so wait for that claim, then the second run is the one
            # still waiting (position 1, one firing run ahead of it).
            self.assertTrue(
                _wait_for(
                    lambda: (sched.get_job_manual_queue(job["id"]) or {}).get(
                        "runningRunId"
                    )
                    == "cron-run-first"
                )
            )
            summary = sched.get_job_manual_queue(job["id"])
            self.assertEqual(summary["runningRunId"], "cron-run-first")
            self.assertEqual(
                [q["runId"] for q in summary["queued"]],
                ["cron-run-second"],
            )
            self.assertEqual(
                [q["queuePosition"] for q in summary["queued"]], [1]
            )
            self.assertEqual(
                [q["runsAhead"] for q in summary["queued"]], [1]
            )
            self.assertIn(job["id"], sched.get_all_manual_queues())
            # Both fire, first one first.
            release.set()
            for run_id in ("cron-run-first", "cron-run-second"):
                result = sched.wait_for_manual_run(run_id, timeout_sec=5.0)
                self.assertEqual(result, {"ok": True, "ran": True, "jobId": job["id"]})
            self.assertEqual(order, [job["id"], job["id"]])

    def test_resume_is_idempotent_and_fires_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = self._store(tmp)
            job = self._job(store)
            self._seed_queued(store, "cron-run-once", job["id"], 60_000)
            fired, release, trigger = self._blocking_trigger()
            sched = self._sched(store, trigger)
            self.assertEqual(sched.recover_manual_runs()["resumed"], 1)
            # Second call: the run is live now, so it is neither
            # resumed again nor interrupted from under the worker.
            second = sched.recover_manual_runs()
            self.assertEqual(second, {"ok": True, "interrupted": 0, "loaded": 0, "resumed": 0})
            release.set()
            result = sched.wait_for_manual_run("cron-run-once", timeout_sec=5.0)
            self.assertEqual(result, {"ok": True, "ran": True, "jobId": job["id"]})
            self.assertEqual(fired, [job["id"]])

    def test_start_resumes_fresh_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = self._store(tmp)
            job = self._job(store)
            self._seed_queued(store, "cron-run-boot", job["id"], 60_000)
            fired = []
            sched = self._sched(store, lambda j: fired.append(j["id"]))
            # The real boot path: start() recovers before polling.
            sched.start()
            try:
                result = sched.wait_for_manual_run("cron-run-boot", timeout_sec=5.0)
                self.assertEqual(result, {"ok": True, "ran": True, "jobId": job["id"]})
                self.assertEqual(fired, [job["id"]])
            finally:
                sched.stop(timeout=2.0)

    def test_resume_failure_never_breaks_recovery(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = self._store(tmp)
            job = self._job(store)
            self._seed_queued(store, "cron-run-fresh", job["id"], 60_000)

            def _boom(*args, **kwargs):
                raise RuntimeError("disk is gone")

            store.list_unfinished_manual_runs = _boom
            sched = self._sched(store, lambda j: None)
            # The listing fails: nothing resumes, but the old
            # interrupt-everything behaviour still runs — the run is
            # recorded honestly instead of vanishing or crashing boot.
            recovered = sched.recover_manual_runs()
            self.assertEqual(recovered["resumed"], 0)
            self.assertEqual(recovered["interrupted"], 1)
            self.assertEqual(
                store.get_manual_run("cron-run-fresh")["status"], "interrupted"
            )


if __name__ == "__main__":
    unittest.main()
