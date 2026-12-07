"""Tests for Run 96 — batched manual-run queue read
``GET /api/cron/queues`` (Run 95 limitation (73)).

Run 95's badge sweep did one GET per job per 5s — chatty on a long
job list. OpenClaw has no batched read at all (it has no per-job
queue view in the first place — see Run 94), so this endpoint is
Elora-only: ``get_all_manual_queues`` returns one map
``{jobId: {jobId, runningRunId, queued: [...]}}`` with the same entry
shape ``get_job_manual_queue`` returns for one job. Jobs with a
firing or waiting run appear — a firing-only job shows with
``runningRunId`` set and ``queued`` empty (Run 98: its card badge
says "Running…"); a deleted job never appears. Positions are
live-only, computed from the in-memory records at read time, never
stored. The HTTP handler is not tested here — the backend cannot be
constructed on this Linux box without PortAudio (Run 87 limitation
(51) class) — it is code-reviewed, like Runs 88–95.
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

from src.memory.cron_scheduler import PcCronScheduler  # noqa: E402
from src.memory.memory_store import MemoryVectorStore  # noqa: E402

PAST_ONCE = "2020-01-01 00:00"


def _wait_for(predicate, timeout=5.0, interval=0.01):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return predicate()


class TestManualRunQueuesBatched(unittest.TestCase):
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

    def _blocking_trigger(self, fired, releases):
        """Block the first len(releases) fires, one per event; later free."""

        def trigger(job):
            fired.append(job)
            index = len(fired)
            if index <= len(releases):
                releases[index - 1].wait(5.0)

        return trigger

    def _enqueue_blocked_set(self, tmp, queued_per_job=(3,)):
        """Create jobs, block the very first fire, enqueue queued runs.

        The manual-run worker is one serial thread for all jobs, so
        only the first job's first run is firing (blocked); every
        other admitted run — same job or another — waits queued
        behind it. Returns (store, sched, jobs, runs, release,
        fired) where runs[job_index] is the admitted run dicts
        (first = firing for job 0, queued for the rest) and release
        frees the blocked first fire.
        """
        store = self._store(tmp)
        jobs = [self._due_daily(store, f"Job {i}") for i in range(len(queued_per_job))]
        release = threading.Event()
        fired = []

        def trigger(job):
            fired.append(job)
            if len(fired) == 1:
                release.wait(5.0)

        sched = self._sched(store, trigger)
        runs = []
        for index, job in enumerate(jobs):
            first = sched.enqueue_job_run(job["id"])
            if index == 0:
                self.assertTrue(
                    _wait_for(
                        lambda run_id=first["runId"]: (
                            sched.get_manual_run(run_id) or {}
                        ).get("status")
                        == "running"
                    )
                )
            runs.append(
                [first]
                + [sched.enqueue_job_run(job["id"]) for _ in range(queued_per_job[index])]
            )
        return store, sched, jobs, runs, release, fired

    # --- empty / shape -------------------------------------------------

    def test_empty_when_nothing_queued(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = self._store(tmp)
            sched = self._sched(store, lambda job: None)
            self.assertEqual(sched.get_all_manual_queues(), {})

    def test_one_job_queued_runs_appear_with_positions(self):
        with tempfile.TemporaryDirectory() as tmp:
            _, sched, jobs, runs, release, _ = self._enqueue_blocked_set(tmp)
            queues = sched.get_all_manual_queues()
            self.assertEqual(list(queues.keys()), [jobs[0]["id"]])
            entry = queues[jobs[0]["id"]]
            self.assertEqual(entry["jobId"], jobs[0]["id"])
            self.assertEqual(entry["runningRunId"], runs[0][0]["runId"])
            self.assertEqual(
                [q["runId"] for q in entry["queued"]],
                [r["runId"] for r in runs[0][1:]],
            )
            self.assertEqual(
                [q["queuePosition"] for q in entry["queued"]], [1, 2, 3]
            )
            # A firing run stands ahead of the whole queue.
            self.assertEqual(
                [q["runsAhead"] for q in entry["queued"]], [1, 2, 3]
            )
            self.assertTrue(
                all(q["createdAtMs"] for q in entry["queued"])
            )
            release.set()
            for run in runs[0]:
                self.assertIsNotNone(
                    sched.wait_for_manual_run(run["runId"], timeout_sec=5.0)
                )

    def test_two_jobs_do_not_leak_into_each_other(self):
        with tempfile.TemporaryDirectory() as tmp:
            _, sched, jobs, runs, release, _ = self._enqueue_blocked_set(
                tmp, queued_per_job=(3, 2)
            )
            queues = sched.get_all_manual_queues()
            self.assertEqual(
                sorted(queues.keys()), sorted(j["id"] for j in jobs)
            )
            # Job 0: one firing run, three queued behind it.
            entry0 = queues[jobs[0]["id"]]
            self.assertEqual(entry0["runningRunId"], runs[0][0]["runId"])
            self.assertEqual(
                [q["runId"] for q in entry0["queued"]],
                [r["runId"] for r in runs[0][1:]],
            )
            self.assertEqual(
                [q["queuePosition"] for q in entry0["queued"]], [1, 2, 3]
            )
            self.assertEqual(
                [q["runsAhead"] for q in entry0["queued"]], [1, 2, 3]
            )
            # Job 1: the single worker is busy with job 0, so even
            # its first run is queued — no firing run of its own, so
            # runsAhead counts only the runs ahead in its own queue.
            entry1 = queues[jobs[1]["id"]]
            self.assertIsNone(entry1["runningRunId"])
            self.assertEqual(
                [q["runId"] for q in entry1["queued"]],
                [r["runId"] for r in runs[1]],
            )
            self.assertEqual(
                [q["queuePosition"] for q in entry1["queued"]], [1, 2, 3]
            )
            self.assertEqual(
                [q["runsAhead"] for q in entry1["queued"]], [0, 1, 2]
            )
            release.set()
            for job_runs in runs:
                for run in job_runs:
                    self.assertIsNotNone(
                        sched.wait_for_manual_run(run["runId"], timeout_sec=5.0)
                    )

    def test_running_only_job_appears_with_empty_queue(self):
        # Run 98 (Run 95 limitation (74)): a firing-only job now
        # appears in the batched map — before, only jobs with waiting
        # runs did, so a run the agent tool enqueued was invisible
        # while it fired. Deliberate behaviour change, not a weakened
        # test: the old test pinned the absence, this one pins the
        # presence (same entry shape as the per-job read).
        with tempfile.TemporaryDirectory() as tmp:
            store = self._store(tmp)
            res = self._due_daily(store)
            release = threading.Event()
            fired = []
            sched = self._sched(store, self._blocking_trigger(fired, [release]))
            first = sched.enqueue_job_run(res["id"])
            self.assertTrue(
                _wait_for(
                    lambda: (sched.get_manual_run(first["runId"]) or {}).get(
                        "status"
                    )
                    == "running"
                )
            )
            # Firing, nothing waiting: the job appears with its
            # running run id and an empty queue — the card badge says
            # "Running…".
            queues = sched.get_all_manual_queues()
            self.assertEqual(list(queues.keys()), [res["id"]])
            entry = queues[res["id"]]
            self.assertEqual(entry["jobId"], res["id"])
            self.assertEqual(entry["runningRunId"], first["runId"])
            self.assertEqual(entry["queued"], [])
            self.assertEqual(entry, sched.get_job_manual_queue(res["id"]))
            release.set()
            self.assertIsNotNone(
                sched.wait_for_manual_run(first["runId"], timeout_sec=5.0)
            )
            self.assertEqual(sched.get_all_manual_queues(), {})

    def test_matches_per_job_read(self):
        with tempfile.TemporaryDirectory() as tmp:
            _, sched, jobs, runs, release, _ = self._enqueue_blocked_set(tmp)
            queues = sched.get_all_manual_queues()
            self.assertEqual(
                queues[jobs[0]["id"]],
                sched.get_job_manual_queue(jobs[0]["id"]),
            )
            release.set()
            for run in runs[0]:
                self.assertIsNotNone(
                    sched.wait_for_manual_run(run["runId"], timeout_sec=5.0)
                )

    def test_deleted_job_is_absent(self):
        with tempfile.TemporaryDirectory() as tmp:
            store, sched, jobs, runs, release, _ = self._enqueue_blocked_set(tmp)
            self.assertTrue(store.delete_cron_job(jobs[0]["id"]))
            # The queued records still exist in memory, but the job
            # is gone — the batched map must not show a ghost badge.
            self.assertEqual(sched.get_all_manual_queues(), {})
            self.assertIsNone(sched.get_job_manual_queue(jobs[0]["id"]))
            release.set()
            for run in runs[0]:
                self.assertIsNotNone(
                    sched.wait_for_manual_run(run["runId"], timeout_sec=5.0)
                )

    def test_queue_empties_when_runs_finish(self):
        with tempfile.TemporaryDirectory() as tmp:
            _, sched, jobs, runs, release, _ = self._enqueue_blocked_set(tmp)
            self.assertEqual(len(sched.get_all_manual_queues()), 1)
            release.set()
            for run in runs[0]:
                self.assertIsNotNone(
                    sched.wait_for_manual_run(run["runId"], timeout_sec=5.0)
                )
            self.assertTrue(
                _wait_for(lambda: sched.get_all_manual_queues() == {})
            )

    def test_positions_move_up_when_first_run_finishes(self):
        with tempfile.TemporaryDirectory() as tmp:
            # Pin the boundary the dashboard relies on: when the
            # firing run finishes, the next queued run starts
            # firing (blocked here on its own event, so the
            # "running" window is observable) and every survivor
            # moves one position up with its runsAhead unchanged —
            # the firing run still stands ahead of the queue.
            store = self._store(tmp)
            res = self._due_daily(store)
            release_first = threading.Event()
            release_second = threading.Event()
            fired = []
            sched = self._sched(
                store,
                self._blocking_trigger(fired, [release_first, release_second]),
            )
            runs = [sched.enqueue_job_run(res["id"]) for _ in range(4)]
            self.assertTrue(
                _wait_for(
                    lambda: (sched.get_manual_run(runs[0]["runId"]) or {}).get(
                        "status"
                    )
                    == "running"
                )
            )
            queues = sched.get_all_manual_queues()
            self.assertEqual(queues[res["id"]]["queued"][0]["runsAhead"], 1)
            release_first.set()
            self.assertTrue(
                _wait_for(
                    lambda: (sched.get_manual_run(runs[1]["runId"]) or {}).get(
                        "status"
                    )
                    == "running"
                )
            )
            queues = sched.get_all_manual_queues()
            entry = queues[res["id"]]
            self.assertEqual(entry["runningRunId"], runs[1]["runId"])
            self.assertEqual(
                [q["runId"] for q in entry["queued"]],
                [r["runId"] for r in runs[2:]],
            )
            self.assertEqual(
                [q["queuePosition"] for q in entry["queued"]], [1, 2]
            )
            self.assertEqual(
                [q["runsAhead"] for q in entry["queued"]], [1, 2]
            )
            release_second.set()
            for run in runs:
                self.assertIsNotNone(
                    sched.wait_for_manual_run(run["runId"], timeout_sec=5.0)
                )


if __name__ == "__main__":
    unittest.main()
