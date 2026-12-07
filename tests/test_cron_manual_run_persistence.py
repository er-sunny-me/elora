"""Tests for Run 92 — durable manual cron run records (OpenClaw
commitCronRunRequests / cron.requestRuns).

Covers the scheduler's durable run records: enqueue persists a queued
row at admission, the worker updates it to running then done with the
result, a restart (a new scheduler on the same store) recovers
unfinished runs as interrupted and reloads finished ones so get/wait
keep working, the finished-records cap prunes the store in step with
memory, and a store that cannot persist never breaks the run. Run 103
adds the same durable-first order to the "queued" and "running"
transitions themselves (a refused run never gets a durable "running"
row). The
HTTP handler and the agent-tool dispatch are not tested here — the
backend cannot be constructed on this Linux box without PortAudio
(Run 87 limitation (51) class) — they are code-reviewed, like Runs
88–91.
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


def _stored_rows(store):
    with store._connect() as conn:
        rows = conn.execute(
            "SELECT run_id, job_id, status, result_json, created_at, finished_at"
            " FROM cron_manual_runs ORDER BY created_at, run_id"
        ).fetchall()
    return [dict(r) for r in rows]


class TestManualRunPersistence(unittest.TestCase):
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

    # --- admission + fire persist --------------------------------------

    def test_enqueue_persists_queued_row(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = self._store(tmp)
            res = self._due_daily(store)
            release = threading.Event()
            sched = self._sched(store, lambda j: release.wait(5.0))
            got = sched.enqueue_job_run(res["id"])
            self.assertTrue(got.get("enqueued"))
            # The durable commit happens at admission — before the
            # worker even fires, the row is already in SQLite. The
            # worker may already have flipped it to "running" by the
            # time this read lands (it fires on its own thread), so
            # the status here is "queued" or "running" — the point is
            # the row exists at all, durably, before the fire.
            rows = _stored_rows(store)
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["run_id"], got["runId"])
            self.assertEqual(rows[0]["job_id"], res["id"])
            self.assertIn(rows[0]["status"], ("queued", "running"))
            self.assertIsNone(rows[0]["result_json"])
            self.assertIsNone(rows[0]["finished_at"])
            release.set()
            self.assertEqual(
                sched.wait_for_manual_run(got["runId"], timeout_sec=5.0),
                {"ok": True, "ran": True, "jobId": res["id"]},
            )

    def test_finished_run_row_is_done_with_result(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = self._store(tmp)
            res = self._due_daily(store)
            sched = self._sched(store, lambda j: None)
            got = sched.enqueue_job_run(res["id"])
            result = sched.wait_for_manual_run(got["runId"], timeout_sec=5.0)
            self.assertEqual(result, {"ok": True, "ran": True, "jobId": res["id"]})
            rows = _stored_rows(store)
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["status"], "done")
            self.assertIsNotNone(rows[0]["finished_at"])
            stored = store.get_manual_run(got["runId"])
            self.assertEqual(stored["status"], "done")
            self.assertEqual(stored["result"], result)
            self.assertEqual(stored["jobId"], res["id"])
            self.assertNotIn("do it", str(stored))

    def test_failed_run_row_records_the_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = self._store(tmp)
            res = self._due_daily(store)

            def trigger(job):
                raise ConnectionError("fetch failed")

            sched = self._sched(store, trigger)
            got = sched.enqueue_job_run(res["id"])
            result = sched.wait_for_manual_run(got["runId"], timeout_sec=5.0)
            self.assertEqual(result["reason"], "network")
            stored = store.get_manual_run(got["runId"])
            self.assertEqual(stored["status"], "done")
            self.assertEqual(stored["result"], result)

    # --- restart recovery ----------------------------------------------

    def test_done_record_survives_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = self._store(tmp)
            res = self._due_daily(store)
            first = self._sched(store, lambda j: None)
            got = first.enqueue_job_run(res["id"])
            result = first.wait_for_manual_run(got["runId"], timeout_sec=5.0)
            self.assertEqual(result, {"ok": True, "ran": True, "jobId": res["id"]})
            # A fresh scheduler on the same store — the restart — has
            # nothing in memory, yet get/wait answer from the durable
            # record instead of reporting the run as unknown.
            second = self._sched(store, lambda j: None)
            record = second.get_manual_run(got["runId"])
            self.assertIsNotNone(record)
            self.assertEqual(record["status"], "done")
            self.assertEqual(record["result"], result)
            self.assertEqual(
                second.wait_for_manual_run(got["runId"], timeout_sec=1.0), result
            )

    def test_unfinished_runs_are_interrupted_on_recovery(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = self._store(tmp)
            res = self._due_daily(store)
            # A crashed process, simulated by hand: a queued run, a
            # running run, and one finished run already in the table.
            store.save_manual_run("cron-run-queued", res["id"], 1000)
            store.save_manual_run("cron-run-running", res["id"], 2000)
            store.update_manual_run("cron-run-running", "running")
            store.save_manual_run("cron-run-done", res["id"], 3000)
            store.update_manual_run(
                "cron-run-done",
                "done",
                result={"ok": True, "ran": True, "jobId": res["id"]},
                finished_at_ms=3001,
            )
            store.save_manual_run("cron-run-alsorunning", res["id"], 4000)
            store.update_manual_run("cron-run-alsorunning", "running")
            sched = self._sched(store, lambda j: None)
            recovered = sched.recover_manual_runs()
            # Run 99: the queued row is from 1970 (created_at=1000),
            # so it is stale and interrupted, not resumed.
            self.assertEqual(
                recovered, {"ok": True, "interrupted": 3, "loaded": 4, "resumed": 0}
            )
            # The unfinished runs now carry an honest interrupted
            # result — the owner sees what happened to them.
            for run_id in ("cron-run-queued", "cron-run-running", "cron-run-alsorunning"):
                stored = store.get_manual_run(run_id)
                self.assertEqual(stored["status"], "interrupted")
                self.assertEqual(
                    stored["result"],
                    {"ok": False, "ran": False, "reason": "interrupted", "jobId": res["id"]},
                )
                self.assertIsNotNone(stored["finishedAtMs"])
                self.assertEqual(
                    sched.wait_for_manual_run(run_id, timeout_sec=1.0),
                    stored["result"],
                )
                self.assertEqual(sched.get_manual_run(run_id)["status"], "interrupted")
            # The finished run is untouched and reloaded into memory.
            done = store.get_manual_run("cron-run-done")
            self.assertEqual(done["status"], "done")
            self.assertEqual(done["result"], {"ok": True, "ran": True, "jobId": res["id"]})
            self.assertEqual(sched.get_manual_run("cron-run-done")["status"], "done")

    def test_recovery_is_idempotent(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = self._store(tmp)
            res = self._due_daily(store)
            store.save_manual_run("cron-run-queued", res["id"], 1000)
            sched = self._sched(store, lambda j: None)
            self.assertEqual(
                sched.recover_manual_runs(),
                {"ok": True, "interrupted": 1, "loaded": 1, "resumed": 0},
            )
            # Second call: nothing left unfinished, nothing new to load.
            self.assertEqual(
                sched.recover_manual_runs(),
                {"ok": True, "interrupted": 0, "loaded": 0, "resumed": 0},
            )

    def test_recovery_skips_runs_live_in_this_process(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = self._store(tmp)
            res = self._due_daily(store)
            release = threading.Event()
            sched = self._sched(store, lambda j: release.wait(5.0))
            got = sched.enqueue_job_run(res["id"])
            self.assertTrue(
                _wait_for(
                    lambda: (sched.get_manual_run(got["runId"]) or {}).get("status")
                    == "running"
                )
            )
            # The run is live in this process — recovery must not mark
            # it interrupted from under the worker.
            recovered = sched.recover_manual_runs()
            self.assertEqual(recovered["interrupted"], 0)
            self.assertEqual(store.get_manual_run(got["runId"])["status"], "running")
            release.set()
            result = sched.wait_for_manual_run(got["runId"], timeout_sec=5.0)
            self.assertEqual(result, {"ok": True, "ran": True, "jobId": res["id"]})
            self.assertEqual(store.get_manual_run(got["runId"])["status"], "done")

    def test_start_recovers_before_polling(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = self._store(tmp)
            res = self._due_daily(store)
            store.save_manual_run("cron-run-queued", res["id"], 1000)
            sched = self._sched(store, lambda j: None)
            sched.start()
            try:
                self.assertEqual(
                    store.get_manual_run("cron-run-queued")["status"], "interrupted"
                )
            finally:
                sched.stop(timeout=2.0)

    # --- fail-safe: persistence must never break the run ---------------

    def test_persistence_failure_never_breaks_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = self._store(tmp)
            res = self._due_daily(store)
            sched = self._sched(store, lambda j: None)

            def _boom(*args, **kwargs):
                raise RuntimeError("disk is gone")

            store.save_manual_run = _boom
            store.update_manual_run = _boom
            store.prune_manual_runs = _boom
            got = sched.enqueue_job_run(res["id"])
            self.assertTrue(got.get("enqueued"))
            result = sched.wait_for_manual_run(got["runId"], timeout_sec=5.0)
            self.assertEqual(result, {"ok": True, "ran": True, "jobId": res["id"]})
            # In-memory record still settles, even with no durable row.
            record = sched.get_manual_run(got["runId"])
            self.assertEqual(record["status"], "done")

    # --- cap: memory and store pruned together -------------------------

    def test_store_cap_prunes_oldest_finished(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = self._store(tmp)
            res = self._due_daily(store)
            for i in range(MAX_MANUAL_RUN_RECORDS + 5):
                run_id = f"cron-run-{i:03d}"
                store.save_manual_run(run_id, res["id"], 1000 + i)
                store.update_manual_run(
                    run_id,
                    "done",
                    result={"ok": True, "ran": True, "jobId": res["id"]},
                    finished_at_ms=1001 + i,
                )
            self.assertEqual(len(_stored_rows(store)), MAX_MANUAL_RUN_RECORDS + 5)
            deleted = store.prune_manual_runs(MAX_MANUAL_RUN_RECORDS)
            self.assertEqual(deleted, 5)
            rows = _stored_rows(store)
            self.assertEqual(len(rows), MAX_MANUAL_RUN_RECORDS)
            self.assertIsNone(store.get_manual_run("cron-run-000"))
            self.assertIsNotNone(store.get_manual_run("cron-run-054"))

    def test_store_never_prunes_unfinished_rows(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = self._store(tmp)
            res = self._due_daily(store)
            store.save_manual_run("cron-run-live", res["id"], 1000)
            for i in range(MAX_MANUAL_RUN_RECORDS + 5):
                run_id = f"cron-run-{i:03d}"
                store.save_manual_run(run_id, res["id"], 2000 + i)
                store.update_manual_run(
                    run_id,
                    "done",
                    result={"ok": True, "ran": True, "jobId": res["id"]},
                    finished_at_ms=2001 + i,
                )
            store.prune_manual_runs(MAX_MANUAL_RUN_RECORDS)
            # The queued row survives even though it is the oldest —
            # only finished rows are ever pruned.
            self.assertEqual(store.get_manual_run("cron-run-live")["status"], "queued")
            self.assertEqual(len(_stored_rows(store)), MAX_MANUAL_RUN_RECORDS + 1)

    def test_enqueue_prunes_store_in_step_with_memory(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = self._store(tmp)
            res = self._due_daily(store)
            sched = self._sched(store, lambda j: None)
            run_ids = []
            for _ in range(MAX_MANUAL_RUN_RECORDS + 5):
                got = sched.enqueue_job_run(res["id"])
                self.assertTrue(got.get("enqueued"))
                run_ids.append(got["runId"])
                settled = sched.wait_for_manual_run(got["runId"], timeout_sec=5.0)
                self.assertEqual(settled, {"ok": True, "ran": True, "jobId": res["id"]})
            self.assertEqual(len(sched._manual_runs), MAX_MANUAL_RUN_RECORDS)
            self.assertEqual(len(_stored_rows(store)), MAX_MANUAL_RUN_RECORDS)
            # Memory and store agree exactly about which runs exist —
            # the same cap pruned both, so no run is visible in one
            # place and missing in the other. (Which of several
            # same-millisecond runs is oldest is tie-broken by run id,
            # so the test compares sets, not positions.)
            stored_ids = {r["run_id"] for r in _stored_rows(store)}
            self.assertEqual(stored_ids, set(sched._manual_runs))
            self.assertIn(run_ids[-1], stored_ids)

    # --- Run 102: "done" is durable-first (limitation (76)) -----------

    def test_done_is_not_visible_before_durable_persist(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = self._store(tmp)
            res = self._due_daily(store)
            sched = self._sched(store, lambda j: None)
            seen_at_done_persist = []
            original_update = store.update_manual_run

            def _spy(run_id, status, result=None, finished_at_ms=None):
                if status == "done":
                    # The in-memory flip to "done" must not have
                    # happened yet: a poller reading get_manual_run
                    # during the persist must still see "running".
                    record = sched.get_manual_run(run_id)
                    seen_at_done_persist.append(
                        record["status"] if record else None
                    )
                return original_update(
                    run_id,
                    status,
                    result=result,
                    finished_at_ms=finished_at_ms,
                )

            store.update_manual_run = _spy
            got = sched.enqueue_job_run(res["id"])
            self.assertTrue(got.get("enqueued"))
            settled = sched.wait_for_manual_run(got["runId"], timeout_sec=5.0)
            self.assertEqual(settled, {"ok": True, "ran": True, "jobId": res["id"]})
            self.assertEqual(seen_at_done_persist, ["running"])
            # And once the waiter woke, both views agree it is done.
            self.assertEqual(
                sched.get_manual_run(got["runId"])["status"], "done"
            )
            rows = _stored_rows(store)
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["status"], "done")
            self.assertIsNotNone(rows[0]["finished_at"])

    def test_finish_prunes_memory_in_step_with_store(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = self._store(tmp)
            res = self._due_daily(store)
            release = threading.Event()
            sched = self._sched(store, lambda j: release.wait(5.0))
            got = sched.enqueue_job_run(res["id"])
            self.assertTrue(got.get("enqueued"))
            # Fill memory to over the cap AFTER admission, so the
            # admission-time prune cannot have run yet: only the
            # finish itself may bring it back to the cap.
            for i in range(MAX_MANUAL_RUN_RECORDS):
                run_id = f"cron-run-seed-{i:03d}"
                sched._manual_runs[run_id] = {
                    "runId": run_id,
                    "jobId": res["id"],
                    "status": "done",
                    "result": {"ok": True, "ran": True, "jobId": res["id"]},
                    "createdAtMs": 1000 + i,
                    "finishedAtMs": 1001 + i,
                }
            release.set()
            settled = sched.wait_for_manual_run(got["runId"], timeout_sec=5.0)
            self.assertEqual(settled, {"ok": True, "ran": True, "jobId": res["id"]})
            # The finish itself pruned the oldest finished record —
            # memory did not wait for the next admission to catch up.
            self.assertEqual(len(sched._manual_runs), MAX_MANUAL_RUN_RECORDS)
            self.assertNotIn("cron-run-seed-000", sched._manual_runs)
            self.assertIn(got["runId"], sched._manual_runs)

    def test_waiter_gets_result_when_finished_record_pruned_at_finish(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = self._store(tmp)
            res = self._due_daily(store)
            release = threading.Event()
            sched = self._sched(store, lambda j: release.wait(5.0))
            got = sched.enqueue_job_run(res["id"])
            self.assertTrue(got.get("enqueued"))
            # The live run is the OLDEST finished record by created
            # time: 50 younger finished records fill the cap, so its
            # own finish prunes it from memory before the event is
            # set. The waiter must still get the result — the event
            # reference survives the prune and the settled row is
            # read back from the store.
            live_created = sched._manual_runs[got["runId"]]["createdAtMs"]
            for i in range(MAX_MANUAL_RUN_RECORDS):
                run_id = f"cron-run-seed-{i:03d}"
                sched._manual_runs[run_id] = {
                    "runId": run_id,
                    "jobId": res["id"],
                    "status": "done",
                    "result": {"ok": True, "ran": True, "jobId": res["id"]},
                    "createdAtMs": live_created + 1000 + i,
                    "finishedAtMs": live_created + 1001 + i,
                }
            release.set()
            settled = sched.wait_for_manual_run(got["runId"], timeout_sec=5.0)
            self.assertEqual(settled, {"ok": True, "ran": True, "jobId": res["id"]})
            self.assertNotIn(got["runId"], sched._manual_runs)
            stored = store.get_manual_run(got["runId"])
            self.assertIsNotNone(stored)
            self.assertEqual(stored["status"], "done")
            self.assertEqual(
                sched.get_manual_run(got["runId"])["status"], "done"
            )

    # --- Run 103: "queued" + "running" are durable-first too
    # (limitation (79)) ------------------------------------------------

    def test_queued_not_visible_before_durable_persist(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = self._store(tmp)
            res = self._due_daily(store)
            sched = self._sched(store, lambda j: None)
            release = threading.Event()
            entered = threading.Event()
            original_save = store.save_manual_run

            def _blocking_save(run_id, job_id, created_at_ms=None):
                entered.set()
                release.wait(5.0)
                return original_save(run_id, job_id, created_at_ms)

            store.save_manual_run = _blocking_save
            try:
                got_holder = {}

                def do_enqueue():
                    got_holder["got"] = sched.enqueue_job_run(res["id"])

                t = threading.Thread(target=do_enqueue, daemon=True)
                t.start()
                self.assertTrue(entered.wait(5.0))
                # While the durable commit is in flight, a reader
                # must not see the run as queued: the admission lock
                # is held across the persist, so the read blocks
                # instead of returning a record the store has no row
                # for. (On the old code the persist ran after the
                # lock released, so this read returned at once.)
                read_done = threading.Event()
                read_result = {}

                def do_read():
                    read_result["queue"] = sched.get_job_manual_queue(res["id"])
                    read_done.set()

                rt = threading.Thread(target=do_read, daemon=True)
                rt.start()
                rt.join(0.5)
                self.assertFalse(read_done.is_set())
                self.assertNotIn("queue", read_result)
                release.set()
                t.join(5.0)
                rt.join(5.0)
                self.assertTrue(read_done.is_set())
                got = got_holder["got"]
                self.assertTrue(got.get("enqueued"))
                # Once admission returned, the durable row exists
                # (the worker fires it right after, so by the time
                # the store is read back it is done).
                self.assertIsNotNone(store.get_manual_run(got["runId"]))
                settled = sched.wait_for_manual_run(got["runId"], timeout_sec=5.0)
                self.assertEqual(
                    settled, {"ok": True, "ran": True, "jobId": res["id"]}
                )
            finally:
                store.save_manual_run = original_save
                release.set()

    def test_running_not_visible_before_durable_persist(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = self._store(tmp)
            res = self._due_daily(store)
            release = threading.Event()
            sched = self._sched(store, lambda j: release.wait(5.0))
            seen_at_running_persist = []
            original_update = store.update_manual_run

            def _spy(run_id, status, result=None, finished_at_ms=None):
                if status == "running":
                    # The in-memory flip to "running" must not have
                    # happened yet: a poller reading get_manual_run
                    # during the persist must still see "queued".
                    record = sched.get_manual_run(run_id)
                    seen_at_running_persist.append(
                        record["status"] if record else None
                    )
                return original_update(
                    run_id,
                    status,
                    result=result,
                    finished_at_ms=finished_at_ms,
                )

            store.update_manual_run = _spy
            try:
                got = sched.enqueue_job_run(res["id"])
                self.assertTrue(got.get("enqueued"))
                # The worker validated, claimed the slot and is about
                # to fire; the trigger blocks, so the run sits
                # "running" in memory and in the store alike.
                self.assertTrue(
                    _wait_for(
                        lambda: (sched.get_manual_run(got["runId"]) or {}).get(
                            "status"
                        )
                        == "running"
                    )
                )
                self.assertEqual(seen_at_running_persist, ["queued"])
                self.assertEqual(
                    store.get_manual_run(got["runId"])["status"], "running"
                )
                release.set()
                settled = sched.wait_for_manual_run(got["runId"], timeout_sec=5.0)
                self.assertEqual(
                    settled, {"ok": True, "ran": True, "jobId": res["id"]}
                )
            finally:
                store.update_manual_run = original_update
                release.set()

    def test_refused_run_never_gets_durable_running_row(self):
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
            seen_statuses = []
            original_update = store.update_manual_run

            def _spy(run_id, status, result=None, finished_at_ms=None):
                seen_statuses.append((run_id, status))
                return original_update(
                    run_id,
                    status,
                    result=result,
                    finished_at_ms=finished_at_ms,
                )

            store.update_manual_run = _spy
            try:
                got = sched.enqueue_job_run(res["id"])
                run_id = got["runId"]
                self.assertTrue(got.get("enqueued"))
                # Worker pickup: the queue drained and the record is
                # still "queued" (Run 103) — it waits for the slot.
                self.assertTrue(
                    _wait_for(
                        lambda: sched._manual_queue.qsize() == 0
                        and (sched.get_manual_run(run_id) or {}).get("status")
                        == "queued"
                    )
                )
                # The owner pauses the job while the run waits.
                store.update_cron_job(res["id"], enabled=False)
                release.set()
                settled = sched.wait_for_manual_run(run_id, timeout_sec=5.0)
                self.assertEqual(settled.get("reason"), "disabled")
                self.assertFalse(settled.get("ran"))
                self.assertEqual(len(fired), 1)
                # The store row went queued -> done, never "running":
                # the run never fired, so no durable "running" row
                # was written for it.
                self.assertNotIn((run_id, "running"), seen_statuses)
                self.assertIn((run_id, "done"), seen_statuses)
                self.assertEqual(
                    store.get_manual_run(run_id)["status"], "done"
                )
            finally:
                store.update_manual_run = original_update
                release.set()
                sched.stop(timeout=2.0)


if __name__ == "__main__":
    unittest.main()
