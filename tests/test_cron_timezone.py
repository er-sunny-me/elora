"""Run 82 — per-job cron timezone (OpenClaw cron tz / activeHours.timezone).

All "now" anchors are fixed UTC instants, so the assertions hold in any
timezone the suite runs in. DST cases use America/New_York's real 2026
transitions (spring forward 2026-03-08, fall back 2026-11-01).
"""

import os
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.memory.cron_scheduler import (  # noqa: E402
    SKIPPED_OUTSIDE_ACTIVE_HOURS,
    PcCronScheduler,
)
from src.memory.cron_timezone import (  # noqa: E402
    TZDATA_AVAILABLE,
    normalize_timezone,
    now_in_timezone,
    resolve_timezone,
    wall_to_epoch_ms,
)
from src.memory.cron_stagger import stable_stagger_offset_ms  # noqa: E402
from src.memory.memory_store import (  # noqa: E402
    MemoryVectorStore,
    can_schedule_reach_active_hours,
    compute_next_run_ms,
)

KOLKATA = "Asia/Kolkata"
NEW_YORK = "America/New_York"


def _utc_ms(year, month, day, hour=0, minute=0):
    return int(
        datetime(year, month, day, hour, minute, tzinfo=timezone.utc).timestamp()
        * 1000
    )


def _utc_dt(year, month, day, hour=0, minute=0):
    return datetime(year, month, day, hour, minute, tzinfo=timezone.utc)


# 2026-12-07 03:00 UTC = 08:30 IST = 22:00 EST (prev day).
NOW_MON_0300Z = _utc_ms(2026, 12, 7, 3, 0)
NOW_MON_1200Z = _utc_ms(2026, 12, 7, 12, 0)
NOW_MON_1700Z = _utc_ms(2026, 12, 7, 17, 0)

DAY = (8 * 60, 22 * 60)  # 08:00-22:00


class TestNormalizeTimezone(unittest.TestCase):
    def test_none_and_blank_mean_local_time(self):
        self.assertIsNone(normalize_timezone(None))
        self.assertIsNone(normalize_timezone(""))
        self.assertIsNone(normalize_timezone("   "))

    def test_known_zones_pass_through(self):
        self.assertEqual(normalize_timezone("UTC"), "UTC")
        self.assertEqual(normalize_timezone("Asia/Kolkata"), KOLKATA)
        self.assertEqual(normalize_timezone("America/New_York"), NEW_YORK)
        self.assertEqual(normalize_timezone("  Asia/Kolkata  "), KOLKATA)

    def test_malformed_names_refused(self):
        for bad in ("../etc/passwd", "America//New_York", "/UTC", "UTC/",
                    "Not A Zone", "a..b", "Mars/Olympus"):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    normalize_timezone(bad)

    def test_non_string_refused(self):
        for bad in (123, ["UTC"], {"zone": "UTC"}):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    normalize_timezone(bad)

    def test_unknown_name_refused_when_tzdata_present(self):
        # On a platform without a tz database nothing can be resolved, so
        # the name is accepted (evaluation fails open there instead).
        if not TZDATA_AVAILABLE:
            self.skipTest("no tz database on this platform")
        with self.assertRaises(ValueError):
            normalize_timezone("Mars/Olympus_Mons")
        with self.assertRaises(ValueError):
            normalize_timezone("utc")  # IANA names are case-sensitive


class TestWallToEpoch(unittest.TestCase):
    def test_kolkata_wall_time(self):
        # 09:00 IST = 03:30 UTC.
        self.assertEqual(
            wall_to_epoch_ms(2026, 12, 7, 9, 0, resolve_timezone(KOLKATA)),
            _utc_ms(2026, 12, 7, 3, 30),
        )

    def test_new_york_winter_wall_time(self):
        # 09:00 EST (UTC-5) = 14:00 UTC.
        self.assertEqual(
            wall_to_epoch_ms(2026, 12, 7, 9, 0, resolve_timezone(NEW_YORK)),
            _utc_ms(2026, 12, 7, 14, 0),
        )

    def test_nonexistent_wall_time_is_none(self):
        # 2026-03-08 02:30 never happens in America/New_York.
        self.assertIsNone(
            wall_to_epoch_ms(2026, 3, 8, 2, 30, resolve_timezone(NEW_YORK))
        )
        # But 03:30 the same day exists (EDT, UTC-4) = 07:30 UTC.
        self.assertEqual(
            wall_to_epoch_ms(2026, 3, 8, 3, 30, resolve_timezone(NEW_YORK)),
            _utc_ms(2026, 3, 8, 7, 30),
        )

    def test_ambiguous_wall_time_takes_first_occurrence(self):
        # 2026-11-01 01:30 happens twice; fold=0 is the first (EDT, UTC-4).
        self.assertEqual(
            wall_to_epoch_ms(2026, 11, 1, 1, 30, resolve_timezone(NEW_YORK)),
            _utc_ms(2026, 11, 1, 5, 30),
        )

    def test_local_time_matches_old_behaviour(self):
        # tz=None is the pre-Run-82 path: naive local wall time.
        dt = datetime(2026, 12, 7, 9, 0)
        self.assertEqual(
            wall_to_epoch_ms(2026, 12, 7, 9, 0, None),
            int(dt.timestamp() * 1000),
        )


class TestNowInTimezone(unittest.TestCase):
    def test_no_zone_returns_input_unchanged(self):
        naive = datetime(2026, 12, 7, 3, 0)
        self.assertEqual(now_in_timezone(None, naive), naive)
        self.assertEqual(now_in_timezone("", naive), naive)

    def test_aware_utc_converts(self):
        # 03:00 UTC is 08:30 IST.
        got = now_in_timezone(KOLKATA, _utc_dt(2026, 12, 7, 3, 0))
        self.assertEqual((got.hour, got.minute), (8, 30))
        self.assertEqual(got.tzinfo.key, KOLKATA)

    def test_unresolvable_zone_fails_open(self):
        naive = datetime(2026, 12, 7, 3, 0)
        self.assertEqual(now_in_timezone("Mars/Olympus", naive), naive)


class TestComputeNextRunWithTimezone(unittest.TestCase):
    def test_daily_in_kolkata(self):
        # 03:00 UTC = 08:30 IST; next 09:00 IST is 03:30 UTC today.
        self.assertEqual(
            compute_next_run_ms("daily", "09:00", NOW_MON_0300Z, timezone=KOLKATA),
            _utc_ms(2026, 12, 7, 3, 30),
        )

    def test_daily_in_new_york(self):
        # 12:00 UTC = 07:00 EST; next 09:00 EST is 14:00 UTC today.
        self.assertEqual(
            compute_next_run_ms("daily", "09:00", NOW_MON_1200Z, timezone=NEW_YORK),
            _utc_ms(2026, 12, 7, 14, 0),
        )

    def test_daily_already_passed_rolls_to_next_day(self):
        # 17:00 UTC = 22:30 IST; next 09:00 IST is tomorrow 03:30 UTC.
        self.assertEqual(
            compute_next_run_ms("daily", "09:00", NOW_MON_1700Z, timezone=KOLKATA),
            _utc_ms(2026, 12, 8, 3, 30),
        )

    def test_daily_skips_nonexistent_dst_wall_time(self):
        # 2026-03-07 12:00 UTC; daily 02:30 NY: 2026-03-08 02:30 does not
        # exist, so the next run is 2026-03-09 02:30 EDT = 06:30 UTC.
        now = _utc_ms(2026, 3, 7, 12, 0)
        self.assertEqual(
            compute_next_run_ms("daily", "02:30", now, timezone=NEW_YORK),
            _utc_ms(2026, 3, 9, 6, 30),
        )

    def test_cron_expression_in_kolkata(self):
        self.assertEqual(
            compute_next_run_ms("cron", "0 9 * * *", NOW_MON_0300Z, timezone=KOLKATA),
            _utc_ms(2026, 12, 7, 3, 30),
        )

    def test_cron_weekday_in_new_york(self):
        # 2026-12-07 is a Monday; "0 9 * * 1" in NY = 14:00 UTC today.
        self.assertEqual(
            compute_next_run_ms("cron", "0 9 * * 1", NOW_MON_1200Z, timezone=NEW_YORK),
            _utc_ms(2026, 12, 7, 14, 0),
        )

    def test_once_clock_time_in_kolkata(self):
        self.assertEqual(
            compute_next_run_ms("once", "09:00", NOW_MON_0300Z, timezone=KOLKATA),
            _utc_ms(2026, 12, 7, 3, 30),
        )

    def test_once_iso_in_kolkata(self):
        # A naive ISO time is read in the job's zone.
        self.assertEqual(
            compute_next_run_ms(
                "once", "2026-12-08 09:00", NOW_MON_0300Z, timezone=KOLKATA
            ),
            _utc_ms(2026, 12, 8, 3, 30),
        )

    def test_once_iso_nonexistent_wall_time_refused(self):
        with self.assertRaises(ValueError):
            compute_next_run_ms(
                "once", "2026-03-08 02:30", NOW_MON_0300Z, timezone=NEW_YORK
            )

    def test_once_iso_ambiguous_wall_time_takes_first(self):
        # 2026-11-01 01:30 NY happens twice; first is EDT = 05:30 UTC.
        self.assertEqual(
            compute_next_run_ms(
                "once", "2026-11-01 01:30", NOW_MON_0300Z, timezone=NEW_YORK
            ),
            _utc_ms(2026, 11, 1, 5, 30),
        )

    def test_interval_ignores_timezone(self):
        # Intervals are durations: 60m from now, in any zone.
        self.assertEqual(
            compute_next_run_ms("interval", "60m", NOW_MON_0300Z, timezone=KOLKATA),
            NOW_MON_0300Z + 60 * 60 * 1000,
        )
        self.assertEqual(
            compute_next_run_ms("interval", "60m", NOW_MON_0300Z, timezone=NEW_YORK),
            NOW_MON_0300Z + 60 * 60 * 1000,
        )

    def test_no_timezone_matches_utc_zone_here(self):
        # Sanity: with an explicit UTC zone the math is the old local-time
        # math evaluated at UTC — the box runs UTC, so both agree.
        self.assertEqual(
            compute_next_run_ms("daily", "09:00", NOW_MON_0300Z, timezone="UTC"),
            compute_next_run_ms("daily", "09:00", NOW_MON_0300Z),
        )


class TestReachCheckWithTimezone(unittest.TestCase):
    def test_interval_anchor_read_in_job_zone(self):
        # A 24h interval anchored at 03:00 UTC fires at 03:00 UTC every
        # day — outside 08:00-22:00 in UTC, but 08:30 IST, inside it.
        self.assertTrue(
            can_schedule_reach_active_hours(
                "interval", "24h", *DAY, NOW_MON_0300Z, timezone=KOLKATA
            )
        )
        self.assertFalse(
            can_schedule_reach_active_hours(
                "interval", "24h", *DAY, NOW_MON_0300Z, timezone="UTC"
            )
        )

    def test_daily_reach_is_zone_clock(self):
        # Daily 09:00 in Kolkata is 09:00 IST — inside the window either
        # way; daily 03:00 Kolkata is 03:00 IST — outside.
        self.assertTrue(
            can_schedule_reach_active_hours(
                "daily", "09:00", *DAY, NOW_MON_0300Z, timezone=KOLKATA
            )
        )
        self.assertFalse(
            can_schedule_reach_active_hours(
                "daily", "03:00", *DAY, NOW_MON_0300Z, timezone=KOLKATA
            )
        )

    def test_cron_reach_is_zone_clock(self):
        self.assertTrue(
            can_schedule_reach_active_hours(
                "cron", "0 9 * * *", *DAY, NOW_MON_0300Z, timezone=NEW_YORK
            )
        )
        self.assertFalse(
            can_schedule_reach_active_hours(
                "cron", "0 3 * * *", *DAY, NOW_MON_0300Z, timezone=NEW_YORK
            )
        )


class TestCreateCronJobTimezone(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.store = MemoryVectorStore(os.path.join(self._tmp.name, "db"))

    def tearDown(self):
        self._tmp.cleanup()

    def test_create_stores_timezone(self):
        res = self.store.create_cron_job(
            "Kolkata brief", "News sunao", "daily", "09:00", timezone=KOLKATA
        )
        self.assertEqual(res["timezone"], KOLKATA)
        jobs = self.store.list_cron_jobs()
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0]["timezone"], KOLKATA)

    def test_create_without_timezone_stays_null(self):
        res = self.store.create_cron_job("Local", "x", "once", "1m")
        self.assertIsNone(res["timezone"])
        self.assertIsNone(self.store.list_cron_jobs()[0]["timezone"])

    def test_unknown_timezone_refused_no_row(self):
        with self.assertRaises(ValueError):
            self.store.create_cron_job(
                "Bad zone", "x", "daily", "09:00", timezone="Mars/Olympus"
            )
        self.assertEqual(self.store.list_cron_jobs(), [])

    def test_reach_check_uses_job_zone(self):
        # Daily 03:00 Kolkata is 03:00 IST — outside 08:00-22:00.
        with self.assertRaises(ValueError):
            self.store.create_cron_job(
                "Night", "x", "daily", "03:00",
                active_hours="08:00-22:00", timezone=KOLKATA,
            )
        # Daily 09:00 Kolkata is 09:00 IST — inside.
        res = self.store.create_cron_job(
            "Morning", "x", "daily", "09:00",
            active_hours="08:00-22:00", timezone=KOLKATA,
        )
        self.assertEqual(res["timezone"], KOLKATA)

    def test_legacy_db_gains_column(self):
        # A pre-Run-82 database has no timezone column; opening it must
        # migrate without data loss, and new jobs can use zones.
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
                active_hours TEXT,
                created_at INTEGER NOT NULL
            )"""
        )
        conn.execute(
            "INSERT INTO cron_jobs (title, instruction, schedule_type,"
            " schedule_value, next_run_at, created_at)"
            " VALUES ('Old', 'x', 'daily', '09:00', 0, 0)"
        )
        conn.commit()
        conn.close()
        store = MemoryVectorStore(legacy_path)
        jobs = store.list_cron_jobs()
        self.assertEqual(len(jobs), 1)
        self.assertIsNone(jobs[0]["timezone"])
        res = store.create_cron_job(
            "Zoned", "x", "daily", "09:00", timezone=NEW_YORK
        )
        self.assertEqual(res["timezone"], NEW_YORK)

    def test_poll_advances_daily_job_in_its_zone(self):
        # A daily 09:00 Kolkata job due at 04:00 UTC (09:30 IST) advances
        # to tomorrow 09:00 IST = 03:30 UTC — not to 09:00 local time.
        # (Run 84: the advance also applies the default 5-minute stagger
        # — daily 09:00 is top-of-hour — so the next run is 03:30 UTC
        # plus this job's deterministic offset, not 03:30 sharp. The
        # inserted row is the first in a fresh DB, so its id is 1.)
        conn = sqlite3.connect(self.store.db_path)
        conn.execute(
            "INSERT INTO cron_jobs (title, instruction, schedule_type,"
            " schedule_value, next_run_at, enabled, timezone, created_at)"
            " VALUES ('Z', 'x', 'daily', '09:00', ?, 1, ?, ?)",
            (_utc_ms(2026, 12, 7, 3, 30), KOLKATA, _utc_ms(2026, 12, 7, 0, 0)),
        )
        conn.commit()
        conn.close()
        due = self.store.poll_due_jobs(now_ms=_utc_ms(2026, 12, 7, 4, 0))
        self.assertEqual([j["title"] for j in due], ["Z"])
        jobs = self.store.list_cron_jobs()
        self.assertEqual(
            jobs[0]["next_run_at"],
            _utc_ms(2026, 12, 8, 3, 30)
            + stable_stagger_offset_ms(1, 300000),
        )


class _ScriptedStore:
    """Minimal store double: poll_due_jobs returns a scripted sequence of
    batches (one batch per poll, then nothing) — mirroring
    test_active_hours so a once job is only seen once."""

    def __init__(self, script):
        self.script = list(script)
        self.recorded = []

    def poll_due_jobs(self, now_ms=None):
        if self.script:
            return [dict(j) for j in self.script.pop(0)]
        return []

    def record_cron_run(self, job_id, outcome):
        self.recorded.append((job_id, outcome))

    def clear_retry(self, job_id):
        pass

    def toggle_cron_job(self, job_id, enabled):
        return True


class TestSchedulerActiveHoursTimezone(unittest.TestCase):
    def setUp(self):
        self._schedulers = []

    def tearDown(self):
        for sched in self._schedulers:
            try:
                sched.stop(timeout=2.0)
            except Exception:
                pass

    def _run(self, jobs, now):
        """Start a scheduler over scripted jobs; return fired + store.

        ``now`` is an aware UTC datetime, so the zone conversion does not
        depend on the box's local timezone.
        """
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

    def _job(self, job_id, tz):
        return {"id": job_id, "title": "Zoned", "schedule_type": "daily",
                "active_hours": "08:00-22:00", "timezone": tz}

    def test_window_read_in_job_zone_fires(self):
        # 03:00 UTC = 08:30 IST: inside 08:00-22:00 in Kolkata, outside
        # it in UTC — the job must fire because its zone says inside.
        fired, store = self._run(
            [self._job(1, KOLKATA)], _utc_dt(2026, 12, 7, 3, 0)
        )
        self.assertEqual([j["id"] for j in fired], [1])
        self.assertEqual(store.recorded, [])

    def test_window_read_in_job_zone_skips(self):
        # 17:00 UTC = 22:30 IST: outside the window in Kolkata.
        fired, store = self._run(
            [self._job(2, KOLKATA)], _utc_dt(2026, 12, 7, 17, 0)
        )
        self.assertEqual(fired, [])
        self.assertEqual(store.recorded, [])

    def test_once_job_skip_in_zone_records(self):
        job = self._job(3, KOLKATA)
        job["schedule_type"] = "once"
        fired, store = self._run([job], _utc_dt(2026, 12, 7, 17, 0))
        self.assertEqual(fired, [])
        self.assertEqual(store.recorded, [(3, SKIPPED_OUTSIDE_ACTIVE_HOURS)])

    def test_unknown_stored_zone_falls_back_to_given_clock(self):
        # A hand-edited zone must not crash the loop or silently kill the
        # job: the window is read on the given clock instead (10:00 UTC
        # is inside 08:00-22:00, so the job fires).
        fired, _ = self._run(
            [self._job(4, "Mars/Olympus")], _utc_dt(2026, 12, 7, 10, 0)
        )
        self.assertEqual([j["id"] for j in fired], [4])

    def test_no_zone_uses_local_time(self):
        # No zone: the window is read in local time. The box runs UTC,
        # so 10:00 UTC is inside and 03:00 UTC is outside.
        fired, _ = self._run(
            [self._job(5, None)], _utc_dt(2026, 12, 7, 10, 0)
        )
        self.assertEqual([j["id"] for j in fired], [5])
        fired, _ = self._run(
            [self._job(6, None)], _utc_dt(2026, 12, 7, 3, 0)
        )
        self.assertEqual(fired, [])


if __name__ == "__main__":
    unittest.main()
