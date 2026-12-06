"""Tests for Run 86 — cron job CRUD hook events (OpenClaw has none).

Covers the store's three new events (created / updated / deleted),
the sanitized payload (no instruction text ever reaches a hook), the
best-effort sink (a throwing sink never breaks a committed CRUD
operation), the boundary that scheduler-internal state changes do NOT
fire ``updated`` (retry re-enable, poll advance, disable-on-final-
failure), the new KNOWN_EVENTS names, and the bundled cron-logger
hook's new fields.
"""

import json
import os
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.intelligence.hooks import HookRegistry, KNOWN_EVENTS  # noqa: E402
from src.memory.cron_events import (  # noqa: E402
    CRON_JOB_CREATED,
    CRON_JOB_DELETED,
    CRON_JOB_FAILED,
    CRON_JOB_UPDATED,
)
from src.memory.cron_scheduler import PcCronScheduler  # noqa: E402
from src.memory.memory_store import MemoryVectorStore  # noqa: E402


def _store(tmp, on_event=None):
    return MemoryVectorStore(
        db_path=os.path.join(tmp, "db"), on_event=on_event
    )


class TestStoreCronJobEvents(unittest.TestCase):
    def test_create_fires_created_event_with_exact_payload(self):
        events = []
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp, on_event=lambda e, p: events.append((e, p)))
            res = store.create_cron_job(
                "Call mum", "SECRET-INSTRUCTION-DO-NOT-LEAK",
                "daily", "09:00",
            )
            self.assertTrue(res["ok"])
        self.assertEqual(len(events), 1)
        event, payload = events[0]
        self.assertEqual(event, CRON_JOB_CREATED)
        self.assertEqual(
            payload,
            {
                "jobId": 1,
                "title": "Call mum",
                "scheduleType": "daily",
                "isRetry": False,
                "scheduleValue": "09:00",
            },
        )
        self.assertNotIn(
            "SECRET-INSTRUCTION-DO-NOT-LEAK", json.dumps(events)
        )

    def test_create_event_fires_after_commit(self):
        # The hook sees the job already stored — the emit happens after
        # the INSERT commits, not before.
        seen = {}

        def on_event(event, payload):
            seen["visible"] = any(
                j["id"] == payload["jobId"]
                for j in store.list_cron_jobs()
            )

        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp, on_event=on_event)
            store.create_cron_job("Ping", "do a thing", "daily", "09:00")
        self.assertTrue(seen["visible"])

    def test_create_failure_fires_no_event(self):
        events = []
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp, on_event=lambda e, p: events.append((e, p)))
            with self.assertRaises(ValueError):
                store.create_cron_job(
                    "Bad zone", "do a thing", "daily", "09:00",
                    timezone="Not/AZone",
                )
            self.assertEqual(store.list_cron_jobs(), [])
        self.assertEqual(events, [])

    def test_toggle_fires_updated_with_enabled_flag(self):
        events = []
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp, on_event=lambda e, p: events.append((e, p)))
            store.create_cron_job("Water", "drink water", "daily", "09:00")
            self.assertTrue(store.toggle_cron_job(1, False))
            self.assertTrue(store.toggle_cron_job(1, True))
        self.assertEqual(
            [e for e, _ in events],
            [CRON_JOB_CREATED, CRON_JOB_UPDATED, CRON_JOB_UPDATED],
        )
        self.assertEqual(events[1][1]["enabled"], False)
        self.assertEqual(events[2][1]["enabled"], True)
        self.assertEqual(events[1][1]["title"], "Water")
        self.assertEqual(events[1][1]["scheduleType"], "daily")
        self.assertFalse(events[1][1]["isRetry"])

    def test_toggle_missing_job_fires_no_event(self):
        events = []
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp, on_event=lambda e, p: events.append((e, p)))
            self.assertFalse(store.toggle_cron_job(999, False))
        self.assertEqual(events, [])

    def test_delete_fires_deleted_event(self):
        events = []
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp, on_event=lambda e, p: events.append((e, p)))
            store.create_cron_job("Old job", "do a thing", "daily", "09:00")
            self.assertTrue(store.delete_cron_job(1))
            self.assertFalse(store.delete_cron_job(1))
        self.assertEqual(
            [e for e, _ in events],
            [CRON_JOB_CREATED, CRON_JOB_DELETED],
        )
        event, payload = events[1]
        self.assertEqual(event, CRON_JOB_DELETED)
        self.assertEqual(payload["jobId"], 1)
        self.assertEqual(payload["title"], "Old job")
        self.assertEqual(payload["scheduleType"], "daily")

    def test_delete_event_fires_after_commit(self):
        # The hook sees the job already gone — the emit happens after
        # the DELETE commits, not before.
        seen = {}

        def on_event(event, payload):
            if event == CRON_JOB_DELETED:
                seen["visible"] = any(
                    j["id"] == payload["jobId"]
                    for j in store.list_cron_jobs()
                )

        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp, on_event=on_event)
            store.create_cron_job("Gone", "do a thing", "daily", "09:00")
            store.delete_cron_job(1)
        self.assertFalse(seen["visible"])

    def test_throwing_sink_does_not_break_crud(self):
        def bad_sink(event, payload):
            raise RuntimeError("sink exploded")

        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp, on_event=bad_sink)
            res = store.create_cron_job("Sink", "do a thing", "daily", "09:00")
            self.assertTrue(res["ok"])
            self.assertTrue(store.toggle_cron_job(1, False))
            self.assertTrue(store.delete_cron_job(1))
            self.assertEqual(store.list_cron_jobs(), [])

    def test_no_event_callback_is_fine(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp)
            res = store.create_cron_job("Plain", "do a thing", "daily", "09:00")
            self.assertTrue(res["ok"])
            self.assertTrue(store.toggle_cron_job(1, False))
            self.assertTrue(store.delete_cron_job(1))

    # --- the boundary: scheduler-internal changes are not "updated" --

    def test_schedule_retry_does_not_fire_updated(self):
        # schedule_retry re-enables a one-shot job so its retry can be
        # polled (Run 81) — that is retry bookkeeping, not an owner
        # mutation, so no updated event fires.
        events = []
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp, on_event=lambda e, p: events.append((e, p)))
            store.create_cron_job("Once", "do a thing", "once", "1m")
            self.assertEqual(store.schedule_retry(1, 30_000), 1)
        self.assertEqual([e for e, _ in events], [CRON_JOB_CREATED])

    def test_poll_disabling_once_job_does_not_fire_updated(self):
        # poll_due_jobs disables a fired one-shot job with its own SQL
        # (Run 81) — also bookkeeping, no updated event.
        events = []
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp, on_event=lambda e, p: events.append((e, p)))
            job = store.create_cron_job("Once", "do a thing", "once", "1m")
            due = store.poll_due_jobs(now_ms=job["nextRunAt"] + 1000)
            self.assertEqual(len(due), 1)
            self.assertEqual(
                [j for j in store.list_cron_jobs() if j["id"] == 1][0]["enabled"],
                0,
            )
        self.assertEqual([e for e, _ in events], [CRON_JOB_CREATED])

    def test_scheduler_final_failure_disables_without_updated(self):
        # End to end across the boundary: create (store event) then a
        # permanent trigger failure (scheduler event). The scheduler's
        # disable-on-final-failure goes through the store's event-free
        # internal setter — the hook sees created + failed, never
        # updated — and the job still ends up disabled.
        events = []
        failed = threading.Event()

        def on_event(event, payload):
            events.append((event, payload))
            if event == CRON_JOB_FAILED:
                failed.set()

        def on_trigger(job):
            raise ValueError("permanent thing broke")

        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp, on_event=on_event)
            job = store.create_cron_job("Doomed", "do a thing", "once", "1m")
            # Make the job due right now (test-only tweak, same as
            # test_pc_agent's "force past timestamp").
            conn = sqlite3.connect(os.path.join(tmp, "db"))
            conn.execute(
                "UPDATE cron_jobs SET next_run_at = ? WHERE id = ?",
                (int(time.time() * 1000) - 1000, job["id"]),
            )
            conn.commit()
            conn.close()
            sched = PcCronScheduler(
                store, on_trigger, poll_interval_sec=0.05, on_event=on_event
            )
            sched.start()
            try:
                self.assertTrue(failed.wait(5.0))
                time.sleep(0.3)
            finally:
                sched.stop(timeout=2.0)
            self.assertEqual(
                [j for j in store.list_cron_jobs() if j["id"] == job["id"]][0]["enabled"],
                0,
            )
        self.assertEqual(
            [e for e, _ in events], [CRON_JOB_CREATED, CRON_JOB_FAILED]
        )


# --- event names + registry -------------------------------------------


class TestCronJobCrudEventNames(unittest.TestCase):
    def test_known_events_include_crud_family(self):
        for event in (CRON_JOB_CREATED, CRON_JOB_UPDATED, CRON_JOB_DELETED):
            self.assertIn(event, KNOWN_EVENTS)

    def test_cron_family_pattern_dispatches_created(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            folder = root / "cron-watcher"
            folder.mkdir()
            (folder / "HOOK.md").write_text(
                "---\nname: cron-watcher\ndescription: test hook\n"
                "events: [cron:*]\n---\n\n# test hook\n",
                encoding="utf-8",
            )
            (folder / "hook.py").write_text(
                "def handle(event, payload):\n"
                "    return {'seen': event, 'job': payload.get('jobId')}\n",
                encoding="utf-8",
            )
            reg = HookRegistry(
                dirs=[str(root)], workspace_opt_in=["cron-watcher"]
            )
            reg.discover()
            self.assertEqual(reg.errors, {})
            res = reg.dispatch(
                CRON_JOB_CREATED,
                {"jobId": 3, "scheduleType": "daily", "scheduleValue": "09:00"},
            )
            self.assertEqual(res["handled"], 1)
            self.assertEqual(
                res["results"][0]["result"],
                {"seen": CRON_JOB_CREATED, "job": 3},
            )

    def test_exact_created_subscription_ignores_updated_and_deleted(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            folder = root / "create-watcher"
            folder.mkdir()
            (folder / "HOOK.md").write_text(
                "---\nname: create-watcher\ndescription: test hook\n"
                "events: [cron:job:created]\n---\n\n# test hook\n",
                encoding="utf-8",
            )
            (folder / "hook.py").write_text(
                "def handle(event, payload):\n    return {'created': True}\n",
                encoding="utf-8",
            )
            reg = HookRegistry(
                dirs=[str(root)], workspace_opt_in=["create-watcher"]
            )
            reg.discover()
            self.assertEqual(reg.errors, {})
            self.assertEqual(reg.dispatch(CRON_JOB_CREATED, {})["handled"], 1)
            self.assertEqual(reg.dispatch(CRON_JOB_UPDATED, {})["handled"], 0)
            self.assertEqual(reg.dispatch(CRON_JOB_DELETED, {})["handled"], 0)


# --- bundled cron-logger hook ------------------------------------------


class TestBundledCronLoggerCrud(unittest.TestCase):
    def _dispatch_to_logger(self, tmp, event, payload):
        reg = HookRegistry(log_dir=tmp)
        reg.discover()
        self.assertIn("cron-logger", [h["name"] for h in reg.list()])
        res = reg.dispatch(event, payload)
        self.assertEqual(res["handled"], 1)
        lines = (Path(tmp) / "hooks.jsonl").read_text(
            encoding="utf-8"
        ).strip().splitlines()
        self.assertEqual(len(lines), 1)
        return json.loads(lines[0])

    def test_logger_writes_created_with_schedule_value(self):
        with tempfile.TemporaryDirectory() as tmp:
            entry = self._dispatch_to_logger(
                tmp,
                CRON_JOB_CREATED,
                {
                    "jobId": 5,
                    "title": "Call mum about the trip",
                    "scheduleType": "daily",
                    "isRetry": False,
                    "scheduleValue": "09:00",
                },
            )
            self.assertEqual(entry["event"], CRON_JOB_CREATED)
            self.assertEqual(entry["jobId"], 5)
            self.assertEqual(entry["scheduleValue"], "09:00")
            self.assertEqual(entry["titleLength"], len("Call mum about the trip"))
            self.assertNotIn("Call mum about the trip", json.dumps(entry))

    def test_logger_writes_updated_with_enabled_flag(self):
        with tempfile.TemporaryDirectory() as tmp:
            entry = self._dispatch_to_logger(
                tmp,
                CRON_JOB_UPDATED,
                {
                    "jobId": 5,
                    "title": "Water",
                    "scheduleType": "daily",
                    "isRetry": False,
                    "enabled": False,
                },
            )
            self.assertEqual(entry["event"], CRON_JOB_UPDATED)
            self.assertIs(entry["enabled"], False)

    def test_logger_writes_deleted(self):
        with tempfile.TemporaryDirectory() as tmp:
            entry = self._dispatch_to_logger(
                tmp,
                CRON_JOB_DELETED,
                {
                    "jobId": 5,
                    "title": "Old job",
                    "scheduleType": "daily",
                    "isRetry": False,
                },
            )
            self.assertEqual(entry["event"], CRON_JOB_DELETED)
            self.assertEqual(entry["jobId"], 5)


if __name__ == "__main__":
    unittest.main()
