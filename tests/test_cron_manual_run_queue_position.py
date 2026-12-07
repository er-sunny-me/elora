"""Tests for Run 94 — manual cron run queue position (Run 93
limitation (70)).

OpenClaw exposes no queue position at all — its ``enqueueRun``
returns only ``{ok, enqueued, runId}`` and its ``queuedManualRuns``
is an unordered ``Map<runId, Promise>`` — so a dashboard could never
say where a queued run stands ("3 runs waiting" was the only thing
the queue-full toast could say, hardcoded). Elora now answers it
three ways: the enqueue response carries ``queuePosition`` /
``runsAhead`` / ``queuedCount`` at admission, the run record carries
the same three live (recomputed on every read while the run is
queued), and ``get_job_manual_queue`` reports a whole job's queue
without knowing any run id. The position is live-only — it is never
stored in the record or the durable row, so a persisted snapshot can
never go stale. The HTTP handler and the agent-tool dispatch are not
tested here — the backend cannot be constructed on this Linux box
without PortAudio (Run 87 limitation (51) class) — they are
code-reviewed, like Runs 88–93.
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


class TestManualRunQueuePosition(unittest.TestCase):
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

    # --- enqueue response carries the position -----------------------

    def test_enqueue_response_carries_position_ahead_and_count(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = self._store(tmp)
            res = self._due_daily(store)
            release_first = threading.Event()
            release_second = threading.Event()
            fired = []
            sched = self._sched(
                store,
                self._blocking_trigger(fired, [release_first, release_second]),
            )
            first = sched.enqueue_job_run(res["id"])
            self.assertEqual(first.get("queuePosition"), 1)
            self.assertEqual(first.get("runsAhead"), 0)
            self.assertEqual(first.get("queuedCount"), 1)
            self.assertTrue(
                _wait_for(
                    lambda: (sched.get_manual_run(first["runId"]) or {}).get("status")
                    == "running"
                )
            )
            second = sched.enqueue_job_run(res["id"])
            third = sched.enqueue_job_run(res["id"])
            fourth = sched.enqueue_job_run(res["id"])
            self.assertEqual(second.get("queuePosition"), 1)
            self.assertEqual(second.get("runsAhead"), 1)
            self.assertEqual(second.get("queuedCount"), 1)
            self.assertEqual(third.get("queuePosition"), 2)
            self.assertEqual(third.get("runsAhead"), 2)
            self.assertEqual(third.get("queuedCount"), 2)
            self.assertEqual(fourth.get("queuePosition"), 3)
            self.assertEqual(fourth.get("runsAhead"), 3)
            self.assertEqual(fourth.get("queuedCount"), 3)
            release_first.set()
            release_second.set()
            for run in (first, second, third, fourth):
                self.assertIsNotNone(
                    sched.wait_for_manual_run(run["runId"], timeout_sec=5.0)
                )
            self.assertEqual(len(fired), 4)

    def test_queue_full_refusal_carries_queued_count_and_creates_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = self._store(tmp)
            res = self._due_daily(store)
            release = threading.Event()
            fired = []

            def trigger(job):
                fired.append(job)
                if len(fired) == 1:
                    release.wait(5.0)

            sched = self._sched(store, trigger)
            first = sched.enqueue_job_run(res["id"])
            self.assertTrue(
                _wait_for(
                    lambda: (sched.get_manual_run(first["runId"]) or {}).get("status")
                    == "running"
                )
            )
            admitted = [sched.enqueue_job_run(res["id"]) for _ in range(3)]
            self.assertTrue(all(r.get("enqueued") for r in admitted))
            self.assertEqual(len(sched._manual_runs), 1 + 3)
            refused = sched.enqueue_job_run(res["id"])
            self.assertEqual(refused.get("reason"), "queue-full")
            self.assertEqual(refused.get("queuedCount"), MAX_QUEUED_MANUAL_RUNS_PER_JOB)
            self.assertEqual(len(sched._manual_runs), 1 + 3)
            self.assertIsNone(sched.get_manual_run("cron-run-does-not-exist"))
            release.set()
            for run in [first] + admitted:
                self.assertIsNotNone(
                    sched.wait_for_manual_run(run["runId"], timeout_sec=5.0)
                )

    # --- record position is live and moves up ------------------------

    def test_record_position_moves_up_as_earlier_runs_finish(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = self._store(tmp)
            res = self._due_daily(store)
            release_first = threading.Event()
            release_second = threading.Event()
            release_third = threading.Event()
            fired = []
            sched = self._sched(
                store,
                self._blocking_trigger(
                    fired, [release_first, release_second, release_third]
                ),
            )
            first = sched.enqueue_job_run(res["id"])
            self.assertTrue(
                _wait_for(
                    lambda: (sched.get_manual_run(first["runId"]) or {}).get("status")
                    == "running"
                )
            )
            second = sched.enqueue_job_run(res["id"])
            third = sched.enqueue_job_run(res["id"])
            record = sched.get_manual_run(third["runId"])
            self.assertEqual(record["status"], "queued")
            self.assertEqual(record["queuePosition"], 2)
            self.assertEqual(record["runsAhead"], 2)
            self.assertEqual(record["queuedCount"], 2)
            # The first run finishes: the second starts, the third
            # moves up to the head of the queue.
            release_first.set()
            self.assertTrue(
                _wait_for(
                    lambda: (sched.get_manual_run(second["runId"]) or {}).get("status")
                    == "running"
                )
            )
            record = sched.get_manual_run(third["runId"])
            self.assertEqual(record["queuePosition"], 1)
            self.assertEqual(record["runsAhead"], 1)
            self.assertEqual(record["queuedCount"], 1)
            # The second finishes: the third is firing, so it has no
            # position any more.
            release_second.set()
            self.assertTrue(
                _wait_for(
                    lambda: (sched.get_manual_run(third["runId"]) or {}).get("status")
                    == "running"
                )
            )
            record = sched.get_manual_run(third["runId"])
            self.assertIsNone(record["queuePosition"])
            self.assertEqual(record["runsAhead"], 0)
            self.assertEqual(record["queuedCount"], 0)
            release_third.set()
            for run in (first, second, third):
                self.assertIsNotNone(
                    sched.wait_for_manual_run(run["runId"], timeout_sec=5.0)
                )

    def test_settled_record_has_no_position(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = self._store(tmp)
            res = self._due_daily(store)
            fired = []
            sched = self._sched(store, lambda job: fired.append(job))
            run = sched.enqueue_job_run(res["id"])
            result = sched.wait_for_manual_run(run["runId"], timeout_sec=5.0)
            self.assertEqual(result, {"ok": True, "ran": True, "jobId": res["id"]})
            record = sched.get_manual_run(run["runId"])
            self.assertEqual(record["status"], "done")
            self.assertIsNone(record["queuePosition"])
            self.assertEqual(record["runsAhead"], 0)
            self.assertEqual(record["queuedCount"], 0)

    # --- per-job queue summary ----------------------------------------

    def test_get_job_manual_queue_shape_order_and_running_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = self._store(tmp)
            res = self._due_daily(store)
            other = self._due_daily(store, title="Other job")
            release_first = threading.Event()
            release_second = threading.Event()
            fired = []
            sched = self._sched(
                store,
                self._blocking_trigger(fired, [release_first, release_second]),
            )
            first = sched.enqueue_job_run(res["id"])
            self.assertTrue(
                _wait_for(
                    lambda: (sched.get_manual_run(first["runId"]) or {}).get("status")
                    == "running"
                )
            )
            second = sched.enqueue_job_run(res["id"])
            third = sched.enqueue_job_run(res["id"])
            # The other job's run must not leak into this job's queue —
            # it waits in its own queue, head of the line there.
            other_run = sched.enqueue_job_run(other["id"])
            summary = sched.get_job_manual_queue(res["id"])
            self.assertEqual(summary["jobId"], res["id"])
            self.assertEqual(summary["runningRunId"], first["runId"])
            self.assertEqual(
                [entry["runId"] for entry in summary["queued"]],
                [second["runId"], third["runId"]],
            )
            self.assertEqual(
                [(e["queuePosition"], e["runsAhead"]) for e in summary["queued"]],
                [(1, 1), (2, 2)],
            )
            self.assertTrue(
                all(e["createdAtMs"] for e in summary["queued"])
            )
            other_summary = sched.get_job_manual_queue(other["id"])
            self.assertIsNone(other_summary["runningRunId"])
            self.assertEqual(
                [(e["queuePosition"], e["runsAhead"]) for e in other_summary["queued"]],
                [(1, 0)],
            )
            self.assertEqual(
                [e["runId"] for e in other_summary["queued"]], [other_run["runId"]]
            )
            release_first.set()
            release_second.set()
            for run in (first, second, third, other_run):
                self.assertIsNotNone(
                    sched.wait_for_manual_run(run["runId"], timeout_sec=5.0)
                )
            settled = sched.get_job_manual_queue(res["id"])
            self.assertIsNone(settled["runningRunId"])
            self.assertEqual(settled["queued"], [])

    def test_get_job_manual_queue_unknown_bad_and_idle(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = self._store(tmp)
            res = self._due_daily(store)
            sched = self._sched(store, lambda job: None)
            self.assertIsNone(sched.get_job_manual_queue(99999))
            self.assertIsNone(sched.get_job_manual_queue("not-an-id"))
            self.assertIsNone(sched.get_job_manual_queue(None))
            idle = sched.get_job_manual_queue(res["id"])
            self.assertEqual(idle, {"jobId": res["id"], "runningRunId": None, "queued": []})

    def test_position_is_per_job_not_global(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = self._store(tmp)
            job_a = self._due_daily(store, title="Job A")
            job_b = self._due_daily(store, title="Job B")
            release = threading.Event()
            fired = []

            def trigger(job):
                fired.append(job)
                if job["id"] == job_a["id"] and len(fired) == 1:
                    release.wait(5.0)

            sched = self._sched(store, trigger)
            a_first = sched.enqueue_job_run(job_a["id"])
            self.assertTrue(
                _wait_for(
                    lambda: (sched.get_manual_run(a_first["runId"]) or {}).get("status")
                    == "running"
                )
            )
            a_second = sched.enqueue_job_run(job_a["id"])
            self.assertEqual(a_second.get("queuePosition"), 1)
            self.assertEqual(a_second.get("runsAhead"), 1)
            # Job B's queue is empty even while A has a run waiting.
            b_first = sched.enqueue_job_run(job_b["id"])
            self.assertEqual(b_first.get("queuePosition"), 1)
            self.assertEqual(b_first.get("runsAhead"), 0)
            self.assertEqual(b_first.get("queuedCount"), 1)
            record_b = sched.get_manual_run(b_first["runId"])
            self.assertEqual(record_b["queuePosition"], 1)
            self.assertEqual(record_b["runsAhead"], 0)
            release.set()
            for run in (a_first, a_second, b_first):
                self.assertIsNotNone(
                    sched.wait_for_manual_run(run["runId"], timeout_sec=5.0)
                )

    # --- position is live-only, never persisted -----------------------

    def test_position_never_stored_in_durable_row(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = self._store(tmp)
            res = self._due_daily(store)
            release = threading.Event()
            fired = []

            def trigger(job):
                fired.append(job)
                if len(fired) == 1:
                    release.wait(5.0)

            sched = self._sched(store, trigger)
            first = sched.enqueue_job_run(res["id"])
            self.assertTrue(
                _wait_for(
                    lambda: (sched.get_manual_run(first["runId"]) or {}).get("status")
                    == "running"
                )
            )
            second = sched.enqueue_job_run(res["id"])
            stored = store.get_manual_run(second["runId"])
            self.assertEqual(stored["status"], "queued")
            self.assertNotIn("queuePosition", stored)
            self.assertNotIn("runsAhead", stored)
            self.assertNotIn("queuedCount", stored)
            release.set()
            for run in (first, second):
                self.assertIsNotNone(
                    sched.wait_for_manual_run(run["runId"], timeout_sec=5.0)
                )

    def test_store_fallback_record_has_settled_queue_shape(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = self._store(tmp)
            res = self._due_daily(store)
            sched = self._sched(store, lambda job: None)
            run = sched.enqueue_job_run(res["id"])
            result = sched.wait_for_manual_run(run["runId"], timeout_sec=5.0)
            self.assertEqual(result, {"ok": True, "ran": True, "jobId": res["id"]})
            # A fresh scheduler on the same store has an empty cache:
            # the record comes back from the durable row, settled.
            sched2 = PcCronScheduler(
                store, lambda job: None, poll_interval_sec=0.05,
                now_fn=lambda: datetime.now(),
            )
            self._schedulers.append(sched2)
            record = sched2.get_manual_run(run["runId"])
            self.assertEqual(record["status"], "done")
            self.assertEqual(record["result"], result)
            self.assertIsNone(record["queuePosition"])
            self.assertEqual(record["runsAhead"], 0)
            self.assertEqual(record["queuedCount"], 0)


if __name__ == "__main__":
    unittest.main()
