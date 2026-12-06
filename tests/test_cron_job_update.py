"""Tests for Run 88 — cron job update (OpenClaw ``cron.update`` /
``applyJobPatch``).

Covers the store's partial patch: only named fields change, the
merged values are validated with creation's guards, a schedule change
recomputes ``next_run_at`` and clears any pending retry, a title-only
change moves nothing, a spent one-shot rescheduled to the future fires
again (unless the patch itself disables it), a paused recurring job
keeps its pause, a no-op patch writes nothing and fires no event, a
missing job returns None, and the ``cron:job:updated`` payload never
carries the instruction text. Also covers the bundled cron-logger's
new ``changed`` / ``timezone`` / ``staggerMs`` fields.
"""

import json
import os
import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.intelligence.hooks import HookRegistry  # noqa: E402
from src.memory.cron_events import CRON_JOB_UPDATED  # noqa: E402
from src.memory.memory_store import (  # noqa: E402
    MemoryVectorStore,
    compute_next_run_ms,
)


def _store(tmp, on_event=None):
    return MemoryVectorStore(
        db_path=os.path.join(tmp, "db"), on_event=on_event
    )


def _row(tmp, job_id):
    conn = sqlite3.connect(os.path.join(tmp, "db"))
    conn.row_factory = sqlite3.Row
    try:
        return dict(
            conn.execute(
                "SELECT * FROM cron_jobs WHERE id = ?", (job_id,)
            ).fetchone()
        )
    finally:
        conn.close()


def _set_spent_once(tmp, job_id, now_ms):
    """Make a once job look fired: disabled, next run in the past."""
    conn = sqlite3.connect(os.path.join(tmp, "db"))
    try:
        conn.execute(
            "UPDATE cron_jobs SET enabled = 0, next_run_at = ? WHERE id = ?",
            (now_ms - 60000, job_id),
        )
        conn.commit()
    finally:
        conn.close()


class TestStoreCronJobUpdate(unittest.TestCase):
    def test_title_only_update_keeps_next_run(self):
        events = []
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp, on_event=lambda e, p: events.append((e, p)))
            res = store.create_cron_job("Old", "SECRET-INSTRUCTION", "daily", "09:00")
            before = res["nextRunAt"]
            events.clear()
            out = store.update_cron_job(res["id"], title="New name")
        self.assertEqual(out["changed"], ["title"])
        self.assertEqual(out["nextRunAt"], before)
        self.assertEqual(out["title"], "New name")
        self.assertEqual(len(events), 1)
        event, payload = events[0]
        self.assertEqual(event, CRON_JOB_UPDATED)
        self.assertEqual(
            payload,
            {
                "jobId": 1,
                "title": "New name",
                "scheduleType": "daily",
                "isRetry": False,
                "changed": ["title"],
            },
        )
        self.assertNotIn("SECRET-INSTRUCTION", json.dumps(events))

    def test_instruction_change_never_leaks_instruction_text(self):
        events = []
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp, on_event=lambda e, p: events.append((e, p)))
            res = store.create_cron_job("Job", "OLD-SECRET", "daily", "09:00")
            events.clear()
            out = store.update_cron_job(res["id"], instruction="NEW-SECRET-TEXT")
        self.assertEqual(out["changed"], ["instruction"])
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0][1]["changed"], ["instruction"])
        self.assertNotIn("NEW-SECRET-TEXT", json.dumps(events))
        self.assertNotIn("OLD-SECRET", json.dumps(events))

    def test_schedule_change_recomputes_next_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp)
            res = store.create_cron_job("Job", "do it", "daily", "09:00")
            now_ms = int(time.time() * 1000)
            out = store.update_cron_job(res["id"], schedule_value="10:00")
        self.assertEqual(
            set(out["changed"]),
            {"scheduleValue", "nextRunAt"},
        )
        expected = compute_next_run_ms(
            "daily", "10:00", now_ms, job_id=res["id"], stagger_ms=None
        )
        self.assertLess(abs(out["nextRunAt"] - expected), 10000)

    def test_schedule_change_clears_pending_retry(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp)
            res = store.create_cron_job("Job", "do it", "daily", "09:00")
            store.schedule_retry(res["id"], 30000)
            row = _row(tmp, res["id"])
            self.assertEqual(row["retry_count"], 1)
            self.assertIsNotNone(row["retry_at"])
            store.update_cron_job(res["id"], schedule_value="10:00")
            row = _row(tmp, res["id"])
            self.assertEqual(row["retry_count"], 0)
            self.assertIsNone(row["retry_at"])

    def test_title_only_update_keeps_pending_retry(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp)
            res = store.create_cron_job("Job", "do it", "daily", "09:00")
            store.schedule_retry(res["id"], 30000)
            store.update_cron_job(res["id"], title="Renamed")
            row = _row(tmp, res["id"])
            self.assertEqual(row["retry_count"], 1)
            self.assertIsNotNone(row["retry_at"])

    def test_noop_update_writes_nothing_and_fires_no_event(self):
        events = []
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp, on_event=lambda e, p: events.append((e, p)))
            res = store.create_cron_job("Job", "do it", "daily", "09:00")
            events.clear()
            out = store.update_cron_job(res["id"], title="Job")
        self.assertEqual(out["changed"], [])
        self.assertEqual(out["nextRunAt"], res["nextRunAt"])
        self.assertEqual(events, [])

    def test_schedule_type_normalization_is_not_a_change(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp)
            res = store.create_cron_job("Job", "do it", "daily", "09:00")
            out = store.update_cron_job(res["id"], schedule_type="Daily")
        self.assertEqual(out["changed"], [])

    def test_missing_job_returns_none_and_fires_no_event(self):
        events = []
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp, on_event=lambda e, p: events.append((e, p)))
            self.assertIsNone(store.update_cron_job(99, title="Nope"))
        self.assertEqual(events, [])

    def test_empty_patch_raises_and_row_unchanged(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp)
            res = store.create_cron_job("Job", "do it", "daily", "09:00")
            with self.assertRaises(ValueError):
                store.update_cron_job(res["id"])
            self.assertEqual(_row(tmp, res["id"])["title"], "Job")

    def test_unknown_field_raises_and_row_unchanged(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp)
            res = store.create_cron_job("Job", "do it", "daily", "09:00")
            with self.assertRaises(TypeError):
                store.update_cron_job(res["id"], titl="typo")
            self.assertEqual(_row(tmp, res["id"])["title"], "Job")

    def test_bad_schedule_raises_and_row_unchanged(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp)
            res = store.create_cron_job("Job", "do it", "daily", "09:00")
            with self.assertRaises(ValueError):
                store.update_cron_job(res["id"], schedule_value="not-a-time")
            row = _row(tmp, res["id"])
            self.assertEqual(row["schedule_value"], "09:00")
            self.assertEqual(row["title"], "Job")

    def test_bad_timezone_raises_and_row_unchanged(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp)
            res = store.create_cron_job("Job", "do it", "daily", "09:00")
            with self.assertRaises(ValueError):
                store.update_cron_job(res["id"], timezone="Mars/Olympus")
            self.assertIsNone(_row(tmp, res["id"])["timezone"])

    def test_bad_active_hours_raises_and_row_unchanged(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp)
            res = store.create_cron_job("Job", "do it", "daily", "09:00")
            with self.assertRaises(ValueError):
                store.update_cron_job(res["id"], active_hours="25:00-26:00")
            self.assertIsNone(_row(tmp, res["id"])["active_hours"])

    def test_unreachable_window_after_schedule_change_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp)
            res = store.create_cron_job(
                "Job", "do it", "daily", "09:00",
                active_hours="08:00-22:00",
            )
            with self.assertRaises(ValueError):
                store.update_cron_job(res["id"], schedule_value="23:00")
            row = _row(tmp, res["id"])
            self.assertEqual(row["schedule_value"], "09:00")

    def test_unreachable_window_after_window_change_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp)
            res = store.create_cron_job("Job", "do it", "daily", "09:00")
            with self.assertRaises(ValueError):
                store.update_cron_job(res["id"], active_hours="10:00-11:00")
            self.assertIsNone(_row(tmp, res["id"])["active_hours"])

    def test_active_hours_can_be_cleared(self):
        events = []
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp, on_event=lambda e, p: events.append((e, p)))
            res = store.create_cron_job(
                "Job", "do it", "daily", "09:00",
                active_hours="08:00-22:00",
            )
            events.clear()
            out = store.update_cron_job(res["id"], active_hours=None)
        self.assertEqual(out["activeHours"], None)
        self.assertIn("activeHours", out["changed"])
        self.assertEqual(events[0][1]["activeHours"], None)

    def test_timezone_change_moves_next_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp)
            res = store.create_cron_job(
                "Job", "do it", "daily", "09:00", timezone="Asia/Kolkata"
            )
            now_ms = int(time.time() * 1000)
            out = store.update_cron_job(res["id"], timezone="America/New_York")
        self.assertIn("timezone", out["changed"])
        expected = compute_next_run_ms(
            "daily", "09:00", now_ms, timezone="America/New_York",
            job_id=res["id"], stagger_ms=None,
        )
        self.assertLess(abs(out["nextRunAt"] - expected), 10000)

    def test_stagger_change_moves_top_of_hour_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp)
            res = store.create_cron_job("Job", "do it", "daily", "09:00")
            now_ms = int(time.time() * 1000)
            out = store.update_cron_job(res["id"], stagger_ms=0)
        self.assertIn("staggerMs", out["changed"])
        expected = compute_next_run_ms(
            "daily", "09:00", now_ms, job_id=res["id"], stagger_ms=0
        )
        self.assertLess(abs(out["nextRunAt"] - expected), 10000)
        # Exact now: the plain 09:00 wall time, no offset.
        self.assertEqual(
            out["nextRunAt"],
            compute_next_run_ms("daily", "09:00", now_ms),
        )

    def test_enabled_via_update(self):
        events = []
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp, on_event=lambda e, p: events.append((e, p)))
            res = store.create_cron_job("Job", "do it", "daily", "09:00")
            events.clear()
            out = store.update_cron_job(res["id"], enabled=False)
            self.assertEqual(_row(tmp, res["id"])["enabled"], 0)
        self.assertEqual(out["changed"], ["enabled"])
        self.assertEqual(events[0][1]["enabled"], False)

    def test_non_bool_enabled_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp)
            res = store.create_cron_job("Job", "do it", "daily", "09:00")
            with self.assertRaises(ValueError):
                store.update_cron_job(res["id"], enabled="yes")
            self.assertEqual(_row(tmp, res["id"])["enabled"], 1)

    def test_empty_title_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp)
            res = store.create_cron_job("Job", "do it", "daily", "09:00")
            with self.assertRaises(ValueError):
                store.update_cron_job(res["id"], title="   ")
            self.assertEqual(_row(tmp, res["id"])["title"], "Job")

    def test_spent_once_rescheduled_to_future_fires_again(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp)
            res = store.create_cron_job("Job", "do it", "once", "10m")
            now_ms = int(time.time() * 1000)
            _set_spent_once(tmp, res["id"], now_ms)
            out = store.update_cron_job(res["id"], schedule_value="2h")
            row = _row(tmp, res["id"])
        self.assertIn("enabled", out["changed"])
        self.assertIn("scheduleValue", out["changed"])
        self.assertEqual(row["enabled"], 1)
        self.assertGreater(row["next_run_at"], now_ms)

    def test_spent_once_with_explicit_disable_stays_disabled(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp)
            res = store.create_cron_job("Job", "do it", "once", "10m")
            now_ms = int(time.time() * 1000)
            _set_spent_once(tmp, res["id"], now_ms)
            store.update_cron_job(
                res["id"], schedule_value="2h", enabled=False
            )
            row = _row(tmp, res["id"])
            self.assertEqual(row["enabled"], 0)
            self.assertGreater(row["next_run_at"], now_ms)

    def test_paused_recurring_keeps_its_pause_on_reschedule(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp)
            res = store.create_cron_job("Job", "do it", "daily", "09:00")
            store.toggle_cron_job(res["id"], False)
            store.update_cron_job(res["id"], schedule_value="10:00")
            row = _row(tmp, res["id"])
            self.assertEqual(row["enabled"], 0)
            self.assertEqual(row["schedule_value"], "10:00")

    def test_update_event_fires_after_commit(self):
        seen = {}

        def on_event(event, payload):
            seen["visible"] = any(
                j["id"] == payload["jobId"] and j["title"] == "Renamed"
                for j in store.list_cron_jobs()
            )

        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp, on_event=on_event)
            res = store.create_cron_job("Job", "do it", "daily", "09:00")
            store.update_cron_job(res["id"], title="Renamed")
        self.assertTrue(seen["visible"])

    def test_throwing_sink_does_not_break_update(self):
        def boom(event, payload):
            raise RuntimeError("sink exploded")

        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp, on_event=boom)
            res = store.create_cron_job("Job", "do it", "daily", "09:00")
            out = store.update_cron_job(res["id"], title="Renamed")
            self.assertEqual(_row(tmp, res["id"])["title"], "Renamed")
        self.assertTrue(out["ok"])


class TestBundledCronLoggerUpdate(unittest.TestCase):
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

    def test_logger_writes_updated_with_changed_fields(self):
        with tempfile.TemporaryDirectory() as tmp:
            entry = self._dispatch_to_logger(
                tmp,
                CRON_JOB_UPDATED,
                {
                    "jobId": 7,
                    "title": "Water the plants",
                    "scheduleType": "daily",
                    "isRetry": False,
                    "changed": ["scheduleValue", "timezone"],
                    "scheduleValue": "10:00",
                    "timezone": "America/New_York",
                },
            )
            self.assertEqual(entry["event"], CRON_JOB_UPDATED)
            self.assertEqual(entry["changed"], ["scheduleValue", "timezone"])
            self.assertEqual(entry["scheduleValue"], "10:00")
            self.assertEqual(entry["timezone"], "America/New_York")
            self.assertEqual(entry["titleLength"], len("Water the plants"))
            self.assertNotIn("Water the plants", json.dumps(entry))

    def test_logger_writes_updated_with_stagger(self):
        with tempfile.TemporaryDirectory() as tmp:
            entry = self._dispatch_to_logger(
                tmp,
                CRON_JOB_UPDATED,
                {
                    "jobId": 7,
                    "title": "Job",
                    "scheduleType": "daily",
                    "isRetry": False,
                    "changed": ["staggerMs"],
                    "staggerMs": 0,
                },
            )
            self.assertEqual(entry["changed"], ["staggerMs"])
            self.assertIs(entry["staggerMs"], 0)


if __name__ == "__main__":
    unittest.main()
