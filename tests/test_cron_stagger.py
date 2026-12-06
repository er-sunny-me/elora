"""Run 84 — schedule-level cron stagger (OpenClaw stagger.ts +
jobs-scheduling.ts).

Recurring top-of-hour schedules (cron minute "0", daily "HH:00") fire
at their base time plus a deterministic per-job offset inside a window
(default 5 min, explicit staggerMs overrides, 0 = exact), so several
09:00 jobs no longer trigger at the same second. All "now" anchors are
fixed UTC instants, so the assertions hold in any timezone.
"""

import os
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.memory.cron_stagger import (  # noqa: E402
    DEFAULT_TOP_OF_HOUR_STAGGER_MS,
    apply_stagger_to_next_run,
    is_top_of_hour_schedule,
    normalize_stagger_ms,
    resolve_default_stagger_ms,
    resolve_effective_stagger_ms,
    stable_stagger_offset_ms,
)
from src.memory.memory_store import (  # noqa: E402
    MemoryVectorStore,
    can_schedule_reach_active_hours,
    compute_next_run_ms,
)


def _utc_ms(year, month, day, hour=0, minute=0, second=0):
    return int(
        datetime(year, month, day, hour, minute, second, tzinfo=timezone.utc).timestamp()
        * 1000
    )


# Monday 2026-12-07 08:59 UTC — one minute before the 09:00 slot.
NOW_MON_0859Z = _utc_ms(2026, 12, 7, 8, 59)
NOW_MON_0904Z = _utc_ms(2026, 12, 7, 9, 4)
DAY = (8 * 60, 22 * 60)  # 08:00-22:00


class TestNormalizeStaggerMs(unittest.TestCase):
    def test_none_means_unset(self):
        self.assertIsNone(normalize_stagger_ms(None))

    def test_zero_is_exact(self):
        self.assertEqual(normalize_stagger_ms(0), 0)
        self.assertEqual(normalize_stagger_ms("0"), 0)

    def test_plain_values(self):
        self.assertEqual(normalize_stagger_ms(300000), 300000)
        self.assertEqual(normalize_stagger_ms("30000"), 30000)
        self.assertEqual(normalize_stagger_ms(" 60000 "), 60000)

    def test_floats_floor(self):
        self.assertEqual(normalize_stagger_ms(5.9), 5)
        self.assertEqual(normalize_stagger_ms("45.9"), 45)

    def test_negative_floors_to_zero(self):
        # OpenClaw floors negatives to 0 (= exact), it does not refuse them.
        self.assertEqual(normalize_stagger_ms(-5), 0)

    def test_garbage_is_none(self):
        for bad in ("abc", "", "   ", [], {}, object()):
            self.assertIsNone(normalize_stagger_ms(bad))

    def test_bool_is_not_a_number(self):
        self.assertIsNone(normalize_stagger_ms(True))
        self.assertIsNone(normalize_stagger_ms(False))

    def test_over_max_is_none(self):
        self.assertIsNone(normalize_stagger_ms(3600001))
        self.assertEqual(normalize_stagger_ms(3600000), 3600000)


class TestIsTopOfHourSchedule(unittest.TestCase):
    def test_cron_top_of_hour(self):
        self.assertTrue(is_top_of_hour_schedule("cron", "0 * * * *"))
        self.assertTrue(is_top_of_hour_schedule("cron", "0 */2 * * *"))
        self.assertTrue(is_top_of_hour_schedule("cron", "0 9-17 * * *"))
        self.assertTrue(is_top_of_hour_schedule("cron", "0 9,12,18 * * *"))
        # "00" is a valid spelling of minute 0 (the matcher accepts it).
        self.assertTrue(is_top_of_hour_schedule("cron", "00 9 * * *"))

    def test_cron_fixed_hour_counts_too(self):
        # Elora deviation from OpenClaw (documented in cron_stagger.py):
        # "0 9 * * *" piles up at 09:00 exactly like "0 * * * *" does
        # every hour, so it gets the default window as well.
        self.assertTrue(is_top_of_hour_schedule("cron", "0 9 * * *"))

    def test_cron_not_top_of_hour(self):
        self.assertFalse(is_top_of_hour_schedule("cron", "30 * * * *"))
        self.assertFalse(is_top_of_hour_schedule("cron", "0,30 * * * *"))
        self.assertFalse(is_top_of_hour_schedule("cron", "*/15 * * * *"))
        self.assertFalse(is_top_of_hour_schedule("cron", "5 9 * * *"))

    def test_cron_garbage_is_false_not_raise(self):
        self.assertFalse(is_top_of_hour_schedule("cron", "0 x * * *"))
        self.assertFalse(is_top_of_hour_schedule("cron", "0 9 * *"))
        self.assertFalse(is_top_of_hour_schedule("cron", "not a cron"))

    def test_daily(self):
        self.assertTrue(is_top_of_hour_schedule("daily", "09:00"))
        self.assertTrue(is_top_of_hour_schedule("daily", "9:00"))
        self.assertFalse(is_top_of_hour_schedule("daily", "09:30"))
        self.assertFalse(is_top_of_hour_schedule("daily", "24:00"))
        self.assertFalse(is_top_of_hour_schedule("daily", "09:60"))
        self.assertFalse(is_top_of_hour_schedule("daily", "morning"))

    def test_once_and_interval_never(self):
        self.assertFalse(is_top_of_hour_schedule("once", "09:00"))
        self.assertFalse(is_top_of_hour_schedule("interval", "60m"))
        self.assertFalse(is_top_of_hour_schedule("bogus", "09:00"))
        self.assertFalse(is_top_of_hour_schedule(None, None))


class TestResolveStagger(unittest.TestCase):
    def test_default_window(self):
        self.assertEqual(
            resolve_default_stagger_ms("cron", "0 * * * *"),
            DEFAULT_TOP_OF_HOUR_STAGGER_MS,
        )
        self.assertEqual(
            resolve_default_stagger_ms("daily", "09:00"),
            DEFAULT_TOP_OF_HOUR_STAGGER_MS,
        )
        self.assertEqual(DEFAULT_TOP_OF_HOUR_STAGGER_MS, 300000)

    def test_default_zero_elsewhere(self):
        self.assertEqual(resolve_default_stagger_ms("daily", "09:30"), 0)
        self.assertEqual(resolve_default_stagger_ms("cron", "30 8 * * *"), 0)
        self.assertEqual(resolve_default_stagger_ms("once", "09:00"), 0)
        self.assertEqual(resolve_default_stagger_ms("interval", "60m"), 0)

    def test_explicit_wins(self):
        self.assertEqual(
            resolve_effective_stagger_ms("daily", "09:00", 60000), 60000
        )
        # Explicit 0 (exact) beats the 5-minute default.
        self.assertEqual(resolve_effective_stagger_ms("daily", "09:00", 0), 0)
        self.assertEqual(
            resolve_effective_stagger_ms("daily", "09:00", "120000"), 120000
        )

    def test_garbage_explicit_falls_back_to_default(self):
        self.assertEqual(
            resolve_effective_stagger_ms("daily", "09:00", "abc"), 300000
        )
        self.assertEqual(
            resolve_effective_stagger_ms("daily", "09:30", "abc"), 0
        )
        self.assertEqual(resolve_effective_stagger_ms("daily", "09:00", None), 300000)


class TestStableStaggerOffset(unittest.TestCase):
    def test_deterministic(self):
        self.assertEqual(
            stable_stagger_offset_ms(1, 300000),
            stable_stagger_offset_ms(1, 300000),
        )
        # int and string forms of the same id share the offset (str()).
        self.assertEqual(
            stable_stagger_offset_ms(1, 300000),
            stable_stagger_offset_ms("1", 300000),
        )

    def test_in_range(self):
        for job_id in range(50):
            offset = stable_stagger_offset_ms(job_id, 300000)
            self.assertGreaterEqual(offset, 0)
            self.assertLess(offset, 300000)

    def test_jobs_spread(self):
        offsets = {stable_stagger_offset_ms(i, 300000) for i in range(50)}
        self.assertGreaterEqual(len(offsets), 10)

    def test_tiny_window_is_zero(self):
        self.assertEqual(stable_stagger_offset_ms(1, 0), 0)
        self.assertEqual(stable_stagger_offset_ms(1, 1), 0)
        self.assertEqual(stable_stagger_offset_ms(1, "garbage"), 0)


class TestApplyStagger(unittest.TestCase):
    @staticmethod
    def _hourly_base(cursor_ms):
        # Next top of the hour strictly after the cursor.
        return ((cursor_ms // 3600000) + 1) * 3600000

    @staticmethod
    def _minutely_base(cursor_ms):
        # Next minute boundary strictly after the cursor.
        return ((cursor_ms // 60000) + 1) * 60000

    def test_zero_offset_is_plain(self):
        self.assertEqual(
            apply_stagger_to_next_run(self._hourly_base, NOW_MON_0859Z, 0),
            _utc_ms(2026, 12, 7, 9, 0),
        )

    def test_offset_shifts_into_window(self):
        # 08:59 now, hourly base 09:00, offset 2:42.913 -> 09:02:42.913.
        self.assertEqual(
            apply_stagger_to_next_run(self._hourly_base, NOW_MON_0859Z, 162913),
            _utc_ms(2026, 12, 7, 9, 2) + 42913,
        )

    def test_passed_slot_advances(self):
        # Minutely base, now 09:04, offset 2 min: cursor 09:02 -> base
        # 09:03 -> shifted 09:05, still ahead. Exact pin.
        self.assertEqual(
            apply_stagger_to_next_run(self._minutely_base, NOW_MON_0904Z, 120000),
            _utc_ms(2026, 12, 7, 9, 5),
        )

    def test_offset_bigger_than_period(self):
        # Minutely base, now 09:04, offset 5 min: cursor 08:59 -> base
        # 09:00 -> shifted 09:05, still ahead.
        self.assertEqual(
            apply_stagger_to_next_run(self._minutely_base, NOW_MON_0904Z, 300000),
            _utc_ms(2026, 12, 7, 9, 5),
        )


class TestComputeNextRunStaggered(unittest.TestCase):
    def test_daily_top_of_hour_uses_job_offset(self):
        offset = stable_stagger_offset_ms(1, 300000)
        self.assertEqual(
            compute_next_run_ms("daily", "09:00", NOW_MON_0859Z, job_id=1),
            _utc_ms(2026, 12, 7, 9, 0) + offset,
        )

    def test_two_jobs_get_different_slots(self):
        first = compute_next_run_ms("daily", "09:00", NOW_MON_0859Z, job_id=1)
        second = compute_next_run_ms("daily", "09:00", NOW_MON_0859Z, job_id=2)
        self.assertNotEqual(first, second)
        for nxt in (first, second):
            self.assertGreaterEqual(nxt, _utc_ms(2026, 12, 7, 9, 0))
            self.assertLess(nxt, _utc_ms(2026, 12, 7, 9, 5))

    def test_cron_top_of_hour_same_offset_as_daily(self):
        # Same job id + same window -> same offset, whichever kind.
        self.assertEqual(
            compute_next_run_ms("cron", "0 * * * *", NOW_MON_0859Z, job_id=1),
            compute_next_run_ms("daily", "09:00", NOW_MON_0859Z, job_id=1),
        )

    def test_non_top_of_hour_is_exact(self):
        self.assertEqual(
            compute_next_run_ms("daily", "09:30", NOW_MON_0859Z, job_id=1),
            _utc_ms(2026, 12, 7, 9, 30),
        )
        self.assertEqual(
            compute_next_run_ms("cron", "30 8 * * *", NOW_MON_0859Z, job_id=1),
            _utc_ms(2026, 12, 8, 8, 30),
        )

    def test_no_job_id_is_exact(self):
        self.assertEqual(
            compute_next_run_ms("daily", "09:00", NOW_MON_0859Z),
            _utc_ms(2026, 12, 7, 9, 0),
        )

    def test_explicit_zero_is_exact(self):
        self.assertEqual(
            compute_next_run_ms("daily", "09:00", NOW_MON_0859Z, job_id=1, stagger_ms=0),
            _utc_ms(2026, 12, 7, 9, 0),
        )

    def test_explicit_window_bounds(self):
        nxt = compute_next_run_ms(
            "daily", "09:00", NOW_MON_0859Z, job_id=1, stagger_ms=60000
        )
        self.assertGreaterEqual(nxt, _utc_ms(2026, 12, 7, 9, 0))
        self.assertLess(nxt, _utc_ms(2026, 12, 7, 9, 1))
        self.assertEqual(
            nxt,
            _utc_ms(2026, 12, 7, 9, 0)
            + stable_stagger_offset_ms(1, 60000),
        )

    def test_once_and_interval_never_stagger(self):
        self.assertEqual(
            compute_next_run_ms("once", "10m", NOW_MON_0859Z, job_id=1),
            NOW_MON_0859Z + 10 * 60 * 1000,
        )
        self.assertEqual(
            compute_next_run_ms("interval", "60m", NOW_MON_0859Z, job_id=1),
            NOW_MON_0859Z + 60 * 60 * 1000,
        )

    def test_passed_slot_goes_to_next_day(self):
        # Job 1's offset is 162913 ms, so its 09:00 slot is 09:02:42.913
        # — already past at 09:04. Next occurrence is tomorrow, same slot.
        self.assertEqual(
            compute_next_run_ms("daily", "09:00", NOW_MON_0904Z, job_id=1),
            _utc_ms(2026, 12, 8, 9, 2) + 42913,
        )

    def test_stagger_uses_job_timezone(self):
        # 03:00 UTC = 08:30 IST; daily 09:00 Kolkata is 03:30 UTC, plus
        # this job's offset inside the same 5-minute window.
        offset = stable_stagger_offset_ms(1, 300000)
        self.assertEqual(
            compute_next_run_ms(
                "daily", "09:00", _utc_ms(2026, 12, 7, 3, 0),
                timezone="Asia/Kolkata", job_id=1,
            ),
            _utc_ms(2026, 12, 7, 3, 30) + offset,
        )

    def test_invalid_schedule_still_raises(self):
        with self.assertRaises(ValueError):
            compute_next_run_ms("cron", "0 x * * *", NOW_MON_0859Z, job_id=1)
        with self.assertRaises(ValueError):
            compute_next_run_ms("bogus", "09:00", NOW_MON_0859Z, job_id=1)


class TestReachCheckStaggered(unittest.TestCase):
    def test_stagger_widens_reach_by_its_window(self):
        # Unstaggered, daily 09:00 can never land in 09:02-09:05...
        self.assertFalse(
            can_schedule_reach_active_hours(
                "daily", "09:00", 9 * 60 + 2, 9 * 60 + 5,
                NOW_MON_0859Z, stagger_ms=0,
            )
        )
        # ...but with the default 5-minute stagger its fire minutes are
        # 09:00-09:04, which overlap the window — so it can fire.
        self.assertTrue(
            can_schedule_reach_active_hours(
                "daily", "09:00", 9 * 60 + 2, 9 * 60 + 5,
                NOW_MON_0859Z, stagger_ms=None,
            )
        )
        # A window starting after the last reachable minute still cannot
        # be reached: max fire is 09:04:59, minute 09:04.
        self.assertFalse(
            can_schedule_reach_active_hours(
                "daily", "09:00", 9 * 60 + 6, 9 * 60 + 10,
                NOW_MON_0859Z, stagger_ms=None,
            )
        )

    def test_stagger_cannot_rescue_a_far_window(self):
        # The Run 80 guard keeps its teeth: daily 03:00 fires at
        # 03:00-03:04 even staggered, so 08:00-22:00 is still unreachable.
        self.assertFalse(
            can_schedule_reach_active_hours("daily", "03:00", *DAY, NOW_MON_0859Z)
        )
        self.assertFalse(
            can_schedule_reach_active_hours(
                "cron", "0 3 * * *", *DAY, NOW_MON_0859Z, stagger_ms=60000
            )
        )
        # ...but a wildcard-hour cron can reach a window its 08:00 slot
        # staggers into: 08:00-08:04 overlaps 08:00-08:05.
        self.assertTrue(
            can_schedule_reach_active_hours(
                "cron", "0 * * * *", 8 * 60, 8 * 60 + 5,
                NOW_MON_0859Z, stagger_ms=None,
            )
        )

    def test_explicit_zero_keeps_refusal(self):
        self.assertFalse(
            can_schedule_reach_active_hours(
                "daily", "03:00", *DAY, NOW_MON_0859Z, stagger_ms=0
            )
        )

    def test_invalid_schedule_still_raises(self):
        # The 5-field shape is validated before the stagger shortcut.
        with self.assertRaises(ValueError):
            can_schedule_reach_active_hours(
                "cron", "0 9 * *", *DAY, NOW_MON_0859Z, stagger_ms=60000
            )
        with self.assertRaises(ValueError):
            can_schedule_reach_active_hours(
                "daily", "not-a-time", *DAY, NOW_MON_0859Z, stagger_ms=60000
            )


class TestCreateCronJobStagger(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.store = MemoryVectorStore(os.path.join(self._tmp.name, "db"))

    def tearDown(self):
        self._tmp.cleanup()

    def _assert_staggered(self, res, window_ms=300000):
        """res.nextRunAt is a :00 slot plus this job's own offset."""
        offset = stable_stagger_offset_ms(res["id"], window_ms)
        base = res["nextRunAt"] - offset
        self.assertEqual(base % 60000, 0, "base slot must be minute-aligned")
        self.assertGreaterEqual(offset, 0)
        self.assertLess(offset, window_ms)
        return base

    def test_create_daily_top_of_hour_staggers(self):
        res = self.store.create_cron_job("Brief", "x", "daily", "09:00")
        self.assertIsNone(res["staggerMs"])
        self._assert_staggered(res)
        stored = self.store.list_cron_jobs()[0]
        self.assertIsNone(stored["stagger_ms"])
        self.assertEqual(stored["next_run_at"], res["nextRunAt"])

    def test_create_daily_off_hour_is_exact(self):
        res = self.store.create_cron_job("Brief", "x", "daily", "09:30")
        self.assertEqual(res["nextRunAt"] % 60000, 0)

    def test_create_cron_fixed_hour_staggers(self):
        res = self.store.create_cron_job("Brief", "x", "cron", "0 9 * * *")
        self._assert_staggered(res)

    def test_create_explicit_zero_is_exact(self):
        res = self.store.create_cron_job(
            "Brief", "x", "daily", "09:00", stagger_ms=0
        )
        self.assertEqual(res["staggerMs"], 0)
        self.assertEqual(res["nextRunAt"] % 60000, 0)

    def test_create_explicit_window_bounds(self):
        res = self.store.create_cron_job(
            "Brief", "x", "daily", "09:00", stagger_ms=120000
        )
        self.assertEqual(res["staggerMs"], 120000)
        self._assert_staggered(res, window_ms=120000)

    def test_create_explicit_string_window(self):
        res = self.store.create_cron_job(
            "Brief", "x", "daily", "09:00", stagger_ms="60000"
        )
        self.assertEqual(res["staggerMs"], 60000)

    def test_create_negative_floors_to_exact(self):
        res = self.store.create_cron_job(
            "Brief", "x", "daily", "09:00", stagger_ms=-5
        )
        self.assertEqual(res["staggerMs"], 0)
        self.assertEqual(res["nextRunAt"] % 60000, 0)

    def test_create_garbage_stagger_refused(self):
        with self.assertRaises(ValueError):
            self.store.create_cron_job(
                "Bad", "x", "daily", "09:00", stagger_ms="abc"
            )
        with self.assertRaises(ValueError):
            self.store.create_cron_job(
                "Bad", "x", "daily", "09:00", stagger_ms=3600001
            )
        self.assertEqual(self.store.list_cron_jobs(), [])

    def test_create_with_window_and_stagger(self):
        # Daily 09:00 + window 09:02-09:05 would be refused unstaggered
        # (09:00 is outside it); the default stagger makes it reachable
        # (fire minutes 09:00-09:04 overlap the window).
        res = self.store.create_cron_job(
            "Brief", "x", "daily", "09:00", active_hours="09:02-09:05"
        )
        self.assertEqual(res["activeHours"], "09:02-09:05")
        # A window starting after the last reachable minute is still
        # refused, and so is a far-away window for a 03:00 job.
        with self.assertRaises(ValueError):
            self.store.create_cron_job(
                "Brief", "x", "daily", "09:00", active_hours="09:06-09:10"
            )
        with self.assertRaises(ValueError):
            self.store.create_cron_job(
                "Night", "x", "daily", "03:00", active_hours="08:00-22:00"
            )

    def test_legacy_db_gains_column(self):
        # A pre-Run-84 database has no stagger_ms column; opening it
        # must migrate without data loss, and new jobs can stagger.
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
                active_hours TEXT, timezone TEXT,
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
        self.assertIsNone(jobs[0]["stagger_ms"])
        res = legacy.create_cron_job("New", "y", "daily", "09:00")
        self.assertIsNone(res["staggerMs"])

    def test_poll_advance_keeps_same_offset(self):
        # A daily 09:00 job due at its staggered slot advances to
        # tomorrow's same slot (same job id -> same offset), exactly
        # 24 hours later — not back to :00 sharp.
        res = self.store.create_cron_job("Brief", "x", "daily", "09:00")
        first_run = res["nextRunAt"]
        due = self.store.poll_due_jobs(now_ms=first_run)
        self.assertEqual([j["title"] for j in due], ["Brief"])
        jobs = self.store.list_cron_jobs()
        self.assertEqual(jobs[0]["next_run_at"], first_run + 24 * 60 * 60 * 1000)

    def test_poll_advance_exact_job_stays_exact(self):
        res = self.store.create_cron_job(
            "Brief", "x", "daily", "09:00", stagger_ms=0
        )
        first_run = res["nextRunAt"]
        self.assertEqual(first_run % 60000, 0)
        due = self.store.poll_due_jobs(now_ms=first_run)
        self.assertEqual([j["title"] for j in due], ["Brief"])
        jobs = self.store.list_cron_jobs()
        self.assertEqual(jobs[0]["next_run_at"], first_run + 24 * 60 * 60 * 1000)
        self.assertEqual(jobs[0]["next_run_at"] % 60000, 0)


if __name__ == "__main__":
    unittest.main()
