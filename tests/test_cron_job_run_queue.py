"""Tests for Run 91 — queued manual cron run (OpenClaw enqueueRun /
waitForManualRun / run-queue).

Covers the scheduler's enqueue_job_run: preflight refusals (same as
run_job_now, minus already-running — Run 93 queues a repeat run
behind the firing one instead of refusing it), the worker firing
through the same _fire_job path (same trigger / retry / events as a
scheduled fire, tagged manual), the fire-time re-validation (a job
paused or deleted between enqueue and fire never reaches on_trigger),
wait/get semantics, the finished callback, and the finished-records
cap. The HTTP handler and the agent-tool dispatch are not tested
here — the backend cannot be constructed on this Linux box without
PortAudio (Run 87 limitation (51) class) — they are code-reviewed,
like Runs 88–90.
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

from src.memory.cron_events import (  # noqa: E402
    CRON_JOB_RETRY,
    CRON_JOB_TRIGGERED,
)
from src.memory.cron_retry import OUTCOME_RETRY_SCHEDULED  # noqa: E402
from src.memory.cron_scheduler import MAX_MANUAL_RUN_RECORDS, PcCronScheduler  # noqa: E402
from src.memory.memory_store import MemoryVectorStore  # noqa: E402

PAST_ONCE = "2020-01-01 00:00"


def _dt(hour, minute=0):
    return datetime(2026, 12, 7, hour, minute)


def _wait_for(predicate, timeout=5.0, interval=0.01):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return predicate()


def _outcomes(store, job_id):
    with store._connect() as conn:
        rows = conn.execute(
            "SELECT outcome FROM cron_runs WHERE job_id = ? ORDER BY id",
            (job_id,),
        ).fetchall()
    return [r[0] for r in rows]


class TestEnqueuePreflight(unittest.TestCase):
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

    def _sched(self, store, on_trigger, events=None, finished=None, now=None):
        sched = PcCronScheduler(
            store,
            on_trigger,
            poll_interval_sec=0.05,
            now_fn=lambda: now or datetime.now(),
            on_event=(
                (lambda e, p: events.append((e, p)))
                if events is not None
                else None
            ),
            on_manual_run_finished=(
                (lambda r: finished.append(r)) if finished is not None else None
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

    def test_missing_job_returns_not_found_without_record(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = self._store(tmp)
            fired = []
            sched = self._sched(store, lambda j: fired.append(j))
            res = sched.enqueue_job_run(99999)
            self.assertEqual(
                res, {"ok": False, "ran": False, "reason": "not_found", "jobId": 99999}
            )
            self.assertEqual(fired, [])
            self.assertEqual(len(sched._manual_runs), 0)

    def test_bad_id_returns_not_found(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = self._store(tmp)
            sched = self._sched(store, lambda j: None)
            self.assertEqual(sched.enqueue_job_run("abc")["reason"], "not_found")
            self.assertEqual(sched.enqueue_job_run(None)["reason"], "not_found")
            self.assertEqual(len(sched._manual_runs), 0)

    def test_disabled_job_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = self._store(tmp)
            res = self._past_once(store)
            store.toggle_cron_job(res["id"], False)
            fired = []
            sched = self._sched(store, lambda j: fired.append(j))
            got = sched.enqueue_job_run(res["id"])
            self.assertEqual(
                got, {"ok": True, "ran": False, "reason": "disabled", "jobId": res["id"]}
            )
            self.assertEqual(fired, [])
            self.assertEqual(len(sched._manual_runs), 0)

    def test_second_enqueue_while_first_runs_queues_behind_it(self):
        # Run 93 (intended behaviour change — was a refusal): a repeat
        # manual run of a firing job is admitted and queues behind
        # it; the serial worker fires it when the first finishes, in
        # admission order, never twice at once.
        with tempfile.TemporaryDirectory() as tmp:
            store = self._store(tmp)
            res = self._due_daily(store)
            release = threading.Event()
            fired = []

            def trigger(job):
                fired.append(job)
                release.wait(5.0)

            sched = self._sched(store, trigger)
            first = sched.enqueue_job_run(res["id"])
            self.assertTrue(first.get("enqueued"))
            # Wait until the worker has claimed the job — only then is
            # the second enqueue about the in-flight run, not about
            # the queue.
            self.assertTrue(
                _wait_for(
                    lambda: (sched.get_manual_run(first["runId"]) or {}).get("status")
                    == "running"
                )
            )
            second = sched.enqueue_job_run(res["id"])
            self.assertTrue(second.get("enqueued"))
            self.assertNotEqual(second["runId"], first["runId"])
            self.assertEqual(len(sched._manual_runs), 2)
            self.assertEqual(
                (sched.get_manual_run(second["runId"]) or {}).get("status"), "queued"
            )
            release.set()
            got = sched.wait_for_manual_run(first["runId"], timeout_sec=5.0)
            self.assertEqual(got, {"ok": True, "ran": True, "jobId": res["id"]})
            got2 = sched.wait_for_manual_run(second["runId"], timeout_sec=5.0)
            self.assertEqual(got2, {"ok": True, "ran": True, "jobId": res["id"]})
            self.assertEqual(len(fired), 2)

    def test_enqueue_during_poll_fire_queues_behind_it(self):
        # Run 93 (intended behaviour change — was a refusal): a manual
        # run enqueued while the poll is firing the same job waits in
        # the queue and fires after the poll fire releases the slot.
        with tempfile.TemporaryDirectory() as tmp:
            store = self._store(tmp)
            res = self._due_daily(store)
            release = threading.Event()
            fired = []

            def trigger(job):
                fired.append(job)
                release.wait(5.0)

            sched = self._sched(store, trigger)
            sched.start()
            # The poll claims the job first; the enqueue must queue
            # behind it instead of refusing.
            self.assertTrue(_wait_for(lambda: len(fired) == 1))
            got = sched.enqueue_job_run(res["id"])
            self.assertTrue(got.get("enqueued"))
            self.assertEqual(len(sched._manual_runs), 1)
            self.assertEqual(
                (sched.get_manual_run(got["runId"]) or {}).get("status"), "queued"
            )
            release.set()
            result = sched.wait_for_manual_run(got["runId"], timeout_sec=5.0)
            self.assertEqual(result, {"ok": True, "ran": True, "jobId": res["id"]})
            self.assertEqual(len(fired), 2)

    # --- the queued fire itself ---------------------------------------

    def test_recurring_run_fires_on_worker_and_keeps_schedule(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = self._store(tmp)
            res = self._due_daily(store)
            before = store.get_cron_job(res["id"])
            fired = []
            events = []
            finished = []
            sched = self._sched(store, lambda j: fired.append(j), events=events, finished=finished)
            got = sched.enqueue_job_run(res["id"])
            self.assertTrue(got.get("ok"))
            self.assertTrue(got.get("enqueued"))
            self.assertTrue(str(got["runId"]).startswith("cron-run-"))
            self.assertEqual(got["jobId"], res["id"])
            # The HTTP handler returns here — the run settles later.
            record = sched.get_manual_run(got["runId"])
            self.assertIsNotNone(record)
            self.assertIn(record["status"], ("queued", "running", "done"))
            self.assertEqual(record["jobId"], res["id"])
            self.assertIsNone(record["result"])
            result = sched.wait_for_manual_run(got["runId"], timeout_sec=5.0)
            self.assertEqual(result, {"ok": True, "ran": True, "jobId": res["id"]})
            self.assertEqual(len(fired), 1)
            self.assertTrue(fired[0].get("manual_run"))
            # The manual run is an extra occurrence: next_run_at is
            # untouched, the job stays enabled, last_run_at is stamped.
            after = store.get_cron_job(res["id"])
            self.assertEqual(after["next_run_at"], before["next_run_at"])
            self.assertTrue(after["enabled"])
            self.assertIsNotNone(after["last_run_at"])
            # The settled record carries the result and no instruction
            # text anywhere; get returns a copy, not the live record.
            record = sched.get_manual_run(got["runId"])
            self.assertEqual(record["status"], "done")
            self.assertEqual(record["result"], result)
            self.assertIsNotNone(record["finishedAtMs"])
            self.assertNotIn("do it", str(record))
            record["status"] = "tampered"
            self.assertEqual(sched.get_manual_run(got["runId"])["status"], "done")
            # The triggered event is tagged manual, like run_job_now.
            triggered = [p for e, p in events if e == CRON_JOB_TRIGGERED]
            self.assertEqual(len(triggered), 1)
            self.assertTrue(triggered[0].get("manual"))
            self.assertNotIn("do it", str(triggered[0]))
            # The finish callback fired exactly once, with the done record.
            self.assertEqual(len(finished), 1)
            self.assertEqual(finished[0]["runId"], got["runId"])
            self.assertEqual(finished[0]["status"], "done")

    def test_once_run_is_consumed_by_worker(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = self._store(tmp)
            res = self._past_once(store)
            fired = []
            sched = self._sched(store, lambda j: fired.append(j))
            got = sched.enqueue_job_run(res["id"])
            result = sched.wait_for_manual_run(got["runId"], timeout_sec=5.0)
            self.assertEqual(result, {"ok": True, "ran": True, "jobId": res["id"]})
            self.assertEqual(len(fired), 1)
            self.assertFalse(store.get_cron_job(res["id"])["enabled"])

    def test_enqueue_works_while_poll_loop_is_stopped(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = self._store(tmp)
            res = self._due_daily(store)
            fired = []
            # The scheduler is never started — the manual-run worker
            # is independent of the poll loop (Run 89 property).
            sched = self._sched(store, lambda j: fired.append(j))
            got = sched.enqueue_job_run(res["id"])
            result = sched.wait_for_manual_run(got["runId"], timeout_sec=5.0)
            self.assertEqual(result, {"ok": True, "ran": True, "jobId": res["id"]})
            self.assertEqual(len(fired), 1)

    def test_transient_failure_schedules_retry_through_queue(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = self._store(tmp)
            res = self._due_daily(store)
            events = []

            def trigger(job):
                raise ConnectionError("fetch failed")

            sched = self._sched(store, trigger, events=events)
            got = sched.enqueue_job_run(res["id"])
            result = sched.wait_for_manual_run(got["runId"], timeout_sec=5.0)
            self.assertEqual(result["ran"], True)
            self.assertEqual(result["reason"], "network")
            self.assertIn(OUTCOME_RETRY_SCHEDULED, _outcomes(store, res["id"]))
            retry_events = [p for e, p in events if e == CRON_JOB_RETRY]
            self.assertEqual(len(retry_events), 1)
            self.assertEqual(retry_events[0].get("category"), "network")

    # --- wait / get semantics ------------------------------------------

    def test_wait_times_out_while_running_then_settles(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = self._store(tmp)
            res = self._due_daily(store)
            release = threading.Event()

            def trigger(job):
                release.wait(5.0)

            sched = self._sched(store, trigger)
            got = sched.enqueue_job_run(res["id"])
            self.assertTrue(
                _wait_for(
                    lambda: (sched.get_manual_run(got["runId"]) or {}).get("status")
                    == "running"
                )
            )
            self.assertIsNone(sched.wait_for_manual_run(got["runId"], timeout_sec=0.2))
            release.set()
            result = sched.wait_for_manual_run(got["runId"], timeout_sec=5.0)
            self.assertEqual(result, {"ok": True, "ran": True, "jobId": res["id"]})

    def test_get_and_wait_unknown_run_return_none(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = self._store(tmp)
            sched = self._sched(store, lambda j: None)
            self.assertIsNone(sched.get_manual_run("cron-run-nope"))
            self.assertIsNone(sched.get_manual_run(123))
            self.assertIsNone(sched.wait_for_manual_run("cron-run-nope", timeout_sec=0.1))
            self.assertIsNone(sched.wait_for_manual_run(None))

    # --- fire-time re-validation ---------------------------------------

    def _two_jobs_blocking_first(self, store, release):
        first = self._due_daily(store, title="First job")
        second = self._due_daily(store, title="Second job")
        fired = []

        def trigger(job):
            fired.append(job)
            if job["id"] == first["id"]:
                release.wait(5.0)

        return first, second, fired, trigger

    def test_disabled_between_enqueue_and_fire_never_fires(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = self._store(tmp)
            release = threading.Event()
            first, second, fired, trigger = self._two_jobs_blocking_first(store, release)
            sched = self._sched(store, trigger)
            first_run = sched.enqueue_job_run(first["id"])
            second_run = sched.enqueue_job_run(second["id"])
            # The first run holds the worker; the second stays queued
            # behind it, so the pause below lands before its fire.
            self.assertTrue(
                _wait_for(
                    lambda: (sched.get_manual_run(first_run["runId"]) or {}).get("status")
                    == "running"
                )
            )
            self.assertEqual(
                (sched.get_manual_run(second_run["runId"]) or {}).get("status"), "queued"
            )
            store.toggle_cron_job(second["id"], False)
            release.set()
            self.assertEqual(
                sched.wait_for_manual_run(first_run["runId"], timeout_sec=5.0),
                {"ok": True, "ran": True, "jobId": first["id"]},
            )
            result = sched.wait_for_manual_run(second_run["runId"], timeout_sec=5.0)
            self.assertEqual(
                result, {"ok": True, "ran": False, "reason": "disabled", "jobId": second["id"]}
            )
            self.assertEqual([j["id"] for j in fired], [first["id"]])

    def test_deleted_between_enqueue_and_fire_reports_not_found(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = self._store(tmp)
            release = threading.Event()
            first, second, fired, trigger = self._two_jobs_blocking_first(store, release)
            sched = self._sched(store, trigger)
            first_run = sched.enqueue_job_run(first["id"])
            second_run = sched.enqueue_job_run(second["id"])
            self.assertTrue(
                _wait_for(
                    lambda: (sched.get_manual_run(first_run["runId"]) or {}).get("status")
                    == "running"
                )
            )
            store.delete_cron_job(second["id"])
            release.set()
            self.assertEqual(
                sched.wait_for_manual_run(first_run["runId"], timeout_sec=5.0),
                {"ok": True, "ran": True, "jobId": first["id"]},
            )
            result = sched.wait_for_manual_run(second_run["runId"], timeout_sec=5.0)
            self.assertEqual(
                result, {"ok": False, "ran": False, "reason": "not_found", "jobId": second["id"]}
            )
            self.assertEqual([j["id"] for j in fired], [first["id"]])

    # --- finished-records cap ------------------------------------------

    def test_finished_records_are_capped(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = self._store(tmp)
            res = self._due_daily(store)
            sched = self._sched(store, lambda j: None)
            run_ids = []
            # Sequential enqueue-wait: each run settles before the
            # next is admitted, so the cap is filled one finished run
            # at a time (a burst would queue instead — Run 93).
            for _ in range(MAX_MANUAL_RUN_RECORDS + 5):
                got = sched.enqueue_job_run(res["id"])
                self.assertTrue(got.get("enqueued"))
                run_ids.append(got["runId"])
                settled = sched.wait_for_manual_run(got["runId"], timeout_sec=5.0)
                self.assertEqual(settled, {"ok": True, "ran": True, "jobId": res["id"]})
            # Every run settled; only the newest MAX records survive,
            # and the earliest ones are gone — never the running ones
            # (there are none left here, but the cap only ever drops
            # finished records by construction).
            self.assertEqual(len(sched._manual_runs), MAX_MANUAL_RUN_RECORDS)
            self.assertIsNone(sched.get_manual_run(run_ids[0]))
            self.assertIsNotNone(sched.get_manual_run(run_ids[-1]))
            self.assertTrue(
                all(
                    r["status"] == "done"
                    for r in sched._manual_runs.values()
                )
            )


if __name__ == "__main__":
    unittest.main()
