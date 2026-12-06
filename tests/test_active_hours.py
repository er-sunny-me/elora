import os
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.memory.active_hours import (  # noqa: E402
    format_active_hours,
    is_minute_in_window,
    is_within_active_hours,
    parse_active_hours,
)
from src.memory.cron_scheduler import (  # noqa: E402
    SKIPPED_OUTSIDE_ACTIVE_HOURS,
    PcCronScheduler,
)
from src.memory.memory_store import (  # noqa: E402
    MemoryVectorStore,
    can_schedule_reach_active_hours,
)

# Fixed local noon/morning anchors; both sides use local time, so the
# assertions hold in any timezone the suite runs in.
AT_03_00 = int(datetime(2026, 12, 7, 3, 0, 0).timestamp() * 1000)
AT_10_00 = int(datetime(2026, 12, 7, 10, 0, 0).timestamp() * 1000)

DAY = (8 * 60, 22 * 60)  # 08:00-22:00
NIGHT = (22 * 60, 6 * 60)  # 22:00-06:00 (overnight)


def _dt(hour, minute=0):
    return datetime(2026, 12, 7, hour, minute, 0)


class TestParseActiveHours(unittest.TestCase):
    def test_valid_forms(self):
        self.assertEqual(parse_active_hours("08:00-22:00"), (480, 1320))
        self.assertEqual(parse_active_hours("22:00-06:00"), (1320, 360))
        self.assertEqual(parse_active_hours("00:00-24:00"), (0, 1440))
        # One-digit hours are accepted and normalized.
        self.assertEqual(parse_active_hours("8:00-9:00"), (480, 540))
        self.assertEqual(parse_active_hours("  08:00-22:00  "), (480, 1320))
        # Spaces around the dash are tolerated (stored form is normalized).
        self.assertEqual(parse_active_hours("08:00 - 22:00"), (480, 1320))
        self.assertEqual(format_active_hours(480, 1320), "08:00-22:00")
        self.assertEqual(format_active_hours(0, 1440), "00:00-24:00")
        # Round-trip through the stored form.
        self.assertEqual(
            parse_active_hours(format_active_hours(1320, 360)), (1320, 360)
        )

    def test_none_and_blank_mean_no_restriction(self):
        self.assertIsNone(parse_active_hours(None))
        self.assertIsNone(parse_active_hours(""))
        self.assertIsNone(parse_active_hours("   "))

    def test_invalid(self):
        for bad in (
            "08:00",
            "08:00-",
            "-22:00",
            "08:00-22:00-23:00",
            "25:00-26:00",
            "08:60-09:00",
            "08:00-24:01",
            "24:00-06:00",  # 24:00 is only allowed as the end
            "8-9",
            "morning-evening",
        ):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    parse_active_hours(bad)

    def test_zero_length_window_is_refused(self):
        # OpenClaw treats start == end as "never active"; Elora refuses it
        # at creation so a job can never be created that silently never fires.
        for bad in ("08:00-08:00", "00:00-00:00", "24:00-24:00"):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    parse_active_hours(bad)

    def test_non_string_is_refused(self):
        with self.assertRaises(ValueError):
            parse_active_hours(800)  # type: ignore[arg-type]


class TestIsWithinActiveHours(unittest.TestCase):
    def test_day_window_boundaries(self):
        # Start inclusive, end exclusive.
        self.assertTrue(is_within_active_hours(*DAY, _dt(8, 0)))
        self.assertTrue(is_within_active_hours(*DAY, _dt(21, 59)))
        self.assertFalse(is_within_active_hours(*DAY, _dt(22, 0)))
        self.assertFalse(is_within_active_hours(*DAY, _dt(7, 59)))
        self.assertFalse(is_within_active_hours(*DAY, _dt(3, 0)))

    def test_overnight_window(self):
        self.assertTrue(is_within_active_hours(*NIGHT, _dt(22, 0)))
        self.assertTrue(is_within_active_hours(*NIGHT, _dt(2, 30)))
        self.assertTrue(is_within_active_hours(*NIGHT, _dt(5, 59)))
        self.assertFalse(is_within_active_hours(*NIGHT, _dt(6, 0)))
        self.assertFalse(is_within_active_hours(*NIGHT, _dt(12, 0)))
        self.assertFalse(is_within_active_hours(*NIGHT, _dt(21, 59)))

    def test_full_day_window(self):
        for h in (0, 6, 12, 23):
            self.assertTrue(is_within_active_hours(0, 1440, _dt(h)))

    def test_minute_helper_matches(self):
        for minute in (0, 479, 480, 1319, 1320, 1439):
            self.assertEqual(
                is_minute_in_window(minute, *DAY),
                is_within_active_hours(*DAY, _dt(minute // 60, minute % 60)),
            )


class TestCanScheduleReachActiveHours(unittest.TestCase):
    def test_daily(self):
        self.assertTrue(
            can_schedule_reach_active_hours("daily", "09:00", *DAY, AT_03_00)
        )
        self.assertFalse(
            can_schedule_reach_active_hours("daily", "03:00", *DAY, AT_03_00)
        )
        self.assertTrue(
            can_schedule_reach_active_hours("daily", "03:00", *NIGHT, AT_10_00)
        )

    def test_once(self):
        # Relative: fires once, soon — the fire-time check decides.
        self.assertTrue(
            can_schedule_reach_active_hours("once", "10m", *DAY, AT_03_00)
        )
        self.assertTrue(
            can_schedule_reach_active_hours("once", "in 15m", *DAY, AT_03_00)
        )
        self.assertFalse(
            can_schedule_reach_active_hours("once", "03:00", *DAY, AT_03_00)
        )
        self.assertTrue(
            can_schedule_reach_active_hours("once", "09:30", *DAY, AT_03_00)
        )
        self.assertFalse(
            can_schedule_reach_active_hours(
                "once", "2026-12-07 03:00", *DAY, AT_03_00
            )
        )
        self.assertTrue(
            can_schedule_reach_active_hours(
                "once", "2026-12-07 21:00", *DAY, AT_03_00
            )
        )

    def test_interval(self):
        self.assertTrue(
            can_schedule_reach_active_hours("interval", "30m", *DAY, AT_03_00)
        )
        # 24h anchored at 03:00: every occurrence is 03:00 — never inside.
        self.assertFalse(
            can_schedule_reach_active_hours("interval", "24h", *DAY, AT_03_00)
        )
        self.assertTrue(
            can_schedule_reach_active_hours("interval", "24h", *DAY, AT_10_00)
        )
        # 12h anchored at 03:00 hits 15:00 — inside; but never 04:00-05:00.
        self.assertTrue(
            can_schedule_reach_active_hours("interval", "12h", *DAY, AT_03_00)
        )
        self.assertFalse(
            can_schedule_reach_active_hours(
                "interval", "12h", 4 * 60, 5 * 60, AT_03_00
            )
        )
        # Whole-day multiples share one clock time; an inside one reaches.
        self.assertTrue(
            can_schedule_reach_active_hours("interval", "100d", *DAY, AT_10_00)
        )
        self.assertFalse(
            can_schedule_reach_active_hours("interval", "100d", *DAY, AT_03_00)
        )

    def test_cron(self):
        self.assertTrue(
            can_schedule_reach_active_hours("cron", "0 9 * * *", *DAY, AT_03_00)
        )
        self.assertFalse(
            can_schedule_reach_active_hours("cron", "0 3 * * *", *DAY, AT_03_00)
        )
        self.assertTrue(
            can_schedule_reach_active_hours(
                "cron", "*/30 22-23 * * *", *NIGHT, AT_10_00
            )
        )
        # Day-of-week only removes days; the 03:00 slot still never reaches.
        self.assertFalse(
            can_schedule_reach_active_hours("cron", "0 3 * * 1", *DAY, AT_03_00)
        )
        # A range of hours crossing into the window reaches.
        self.assertTrue(
            can_schedule_reach_active_hours("cron", "0 2-4 * * *", *NIGHT, AT_10_00)
        )

    def test_invalid_schedule_raises(self):
        with self.assertRaises(ValueError):
            can_schedule_reach_active_hours("daily", "not-a-time", *DAY, AT_03_00)
        with self.assertRaises(ValueError):
            can_schedule_reach_active_hours("cron", "0 9 * *", *DAY, AT_03_00)
        with self.assertRaises(ValueError):
            can_schedule_reach_active_hours("bogus", "09:00", *DAY, AT_03_00)


class TestCreateCronJobActiveHours(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.store = MemoryVectorStore(os.path.join(self._tmp.name, "db"))

    def tearDown(self):
        self._tmp.cleanup()

    def test_create_stores_normalized_window(self):
        res = self.store.create_cron_job(
            "Morning brief", "News sunao", "daily", "09:00",
            active_hours="8:00-22:00",
        )
        self.assertEqual(res["activeHours"], "08:00-22:00")
        jobs = self.store.list_cron_jobs()
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0]["active_hours"], "08:00-22:00")

    def test_create_without_window_stays_null(self):
        res = self.store.create_cron_job(
            "Water", "Paani peelo", "once", "1m",
        )
        self.assertIsNone(res["activeHours"])
        self.assertIsNone(self.store.list_cron_jobs()[0]["active_hours"])

    def test_invalid_window_refused(self):
        with self.assertRaises(ValueError):
            self.store.create_cron_job(
                "Bad", "x", "daily", "09:00", active_hours="08:00-08:00",
            )
        with self.assertRaises(ValueError):
            self.store.create_cron_job(
                "Bad", "x", "daily", "09:00", active_hours="morning",
            )
        self.assertEqual(self.store.list_cron_jobs(), [])

    def test_unreachable_schedule_refused(self):
        # Daily 03:00 can never fire inside 08:00-22:00.
        with self.assertRaises(ValueError):
            self.store.create_cron_job(
                "Night brief", "x", "daily", "03:00",
                active_hours="08:00-22:00",
            )
        with self.assertRaises(ValueError):
            self.store.create_cron_job(
                "Night cron", "x", "cron", "0 3 * * *",
                active_hours="08:00-22:00",
            )
        self.assertEqual(self.store.list_cron_jobs(), [])

    def test_legacy_db_gains_column(self):
        # A pre-Run-80 database has no active_hours column; opening it
        # must migrate without data loss, and new jobs can use windows.
        legacy_path = os.path.join(self._tmp.name, "legacy.db")
        conn = sqlite3.connect(legacy_path)
        conn.execute(
            """CREATE TABLE cron_jobs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                title TEXT NOT NULL, instruction TEXT NOT NULL,
                schedule_type TEXT NOT NULL, schedule_value TEXT NOT NULL,
                next_run_at INTEGER NOT NULL, last_run_at INTEGER,
                enabled INTEGER NOT NULL DEFAULT 1,
                auto_execute INTEGER NOT NULL DEFAULT 0,
                action_type TEXT NOT NULL DEFAULT 'agent',
                action_target TEXT NOT NULL DEFAULT '',
                created_at INTEGER NOT NULL)"""
        )
        conn.execute(
            """CREATE TABLE cron_runs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                job_id INTEGER NOT NULL, started_at INTEGER NOT NULL,
                outcome TEXT NOT NULL)"""
        )
        conn.execute(
            "INSERT INTO cron_jobs (title, instruction, schedule_type,"
            " schedule_value, next_run_at, created_at)"
            " VALUES ('Old', 'x', 'daily', '09:00', 9999999999999, 1)"
        )
        conn.commit()
        conn.close()
        legacy = MemoryVectorStore(legacy_path)
        jobs = legacy.list_cron_jobs()
        self.assertEqual(len(jobs), 1)
        self.assertIsNone(jobs[0]["active_hours"])
        res = legacy.create_cron_job(
            "New", "y", "daily", "09:00", active_hours="08:00-22:00",
        )
        self.assertEqual(res["activeHours"], "08:00-22:00")


class _ScriptedStore:
    """Minimal store double: poll_due_jobs returns a scripted sequence."""

    def __init__(self, script):
        self.script = list(script)
        self.recorded = []

    def poll_due_jobs(self):
        if self.script:
            return list(self.script.pop(0))
        return []

    def record_cron_run(self, job_id, outcome):
        self.recorded.append((job_id, outcome))


class TestSchedulerActiveHours(unittest.TestCase):
    def setUp(self):
        self._schedulers = []

    def tearDown(self):
        for sched in self._schedulers:
            try:
                sched.stop(timeout=2.0)
            except Exception:
                pass

    def _run(self, jobs, now):
        """Start a scheduler over scripted jobs; return fired + store."""
        fired = []
        event = threading.Event()

        def on_trigger(job):
            fired.append(job)
            event.set()

        store = _ScriptedStore([jobs])
        sched = PcCronScheduler(
            store, on_trigger, poll_interval_sec=0.05,
            now_fn=lambda: now,
        )
        self._schedulers.append(sched)
        sched.start()
        event.wait(1.0)
        time.sleep(0.2)
        sched.stop(timeout=2.0)
        return fired, store

    def test_job_inside_window_fires(self):
        job = {"id": 1, "title": "Day job", "schedule_type": "daily",
               "active_hours": "08:00-22:00"}
        fired, store = self._run([job], _dt(10, 0))
        self.assertEqual([j["id"] for j in fired], [1])
        self.assertEqual(store.recorded, [])

    def test_job_outside_window_skipped_recurring(self):
        job = {"id": 2, "title": "Day job", "schedule_type": "daily",
               "active_hours": "08:00-22:00"}
        fired, store = self._run([job], _dt(3, 0))
        self.assertEqual(fired, [])
        # Recurring: no run recorded — it simply waits for next occurrence.
        self.assertEqual(store.recorded, [])

    def test_once_job_outside_window_records_skip(self):
        job = {"id": 3, "title": "Once", "schedule_type": "once",
               "active_hours": "08:00-22:00"}
        fired, store = self._run([job], _dt(3, 0))
        self.assertEqual(fired, [])
        self.assertEqual(store.recorded, [(3, SKIPPED_OUTSIDE_ACTIVE_HOURS)])

    def test_overnight_window(self):
        job = {"id": 4, "title": "Night job", "schedule_type": "daily",
               "active_hours": "22:00-06:00"}
        fired, _ = self._run([job], _dt(2, 30))
        self.assertEqual([j["id"] for j in fired], [4])
        fired, _ = self._run([job], _dt(12, 0))
        self.assertEqual(fired, [])

    def test_no_window_fires_any_time(self):
        job = {"id": 5, "title": "Anytime", "schedule_type": "daily",
               "active_hours": None}
        fired, _ = self._run([job], _dt(3, 0))
        self.assertEqual([j["id"] for j in fired], [5])

    def test_invalid_stored_window_fails_open(self):
        # A hand-edited/corrupt window must not silently kill the job.
        job = {"id": 6, "title": "Corrupt", "schedule_type": "daily",
               "active_hours": "garbage"}
        fired, _ = self._run([job], _dt(3, 0))
        self.assertEqual([j["id"] for j in fired], [6])

    def test_mixed_batch_only_outside_jobs_skip(self):
        jobs = [
            {"id": 7, "title": "Day", "schedule_type": "daily",
             "active_hours": "08:00-22:00"},
            {"id": 8, "title": "Night", "schedule_type": "daily",
             "active_hours": "22:00-06:00"},
        ]
        fired, _ = self._run(jobs, _dt(10, 0))
        self.assertEqual([j["id"] for j in fired], [7])


if __name__ == "__main__":
    unittest.main()
