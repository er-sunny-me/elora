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
    next_window_open,
    parse_active_hours,
)
from src.memory.cron_scheduler import (  # noqa: E402
    CRON_JOB_SKIPPED,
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


# --- Run 110: next window opening + one-shot deferral -----------------


def _fdt(hour, minute=0):
    """Fake clock for the deferral tests: 2027-06-01, so the deferred
    time (that morning) is always in the real future and the loop can
    never re-claim it mid-test."""
    return datetime(2027, 6, 1, hour, minute, 0)


class TestNextWindowOpen(unittest.TestCase):
    def test_before_start_opens_today(self):
        self.assertEqual(
            next_window_open(480, _dt(3, 0)), datetime(2026, 12, 7, 8, 0)
        )

    def test_after_end_opens_tomorrow(self):
        self.assertEqual(
            next_window_open(480, _dt(23, 0)), datetime(2026, 12, 8, 8, 0)
        )

    def test_exactly_at_end_opens_tomorrow(self):
        # End is exclusive: 22:00 is outside, so the next opening is
        # tomorrow's 08:00.
        self.assertEqual(
            next_window_open(480, _dt(22, 0)), datetime(2026, 12, 8, 8, 0)
        )

    def test_overnight_window_opens_tonight(self):
        # 12:00 and 07:00 are both outside 22:00-06:00; the window
        # opens tonight at 22:00 either way.
        self.assertEqual(
            next_window_open(1320, _dt(12, 0)), datetime(2026, 12, 7, 22, 0)
        )
        self.assertEqual(
            next_window_open(1320, _dt(7, 0)), datetime(2026, 12, 7, 22, 0)
        )

    def test_midnight_end_window(self):
        # 08:00-24:00: 07:00 opens today, 23:30 is inside so the next
        # opening is tomorrow.
        self.assertEqual(
            next_window_open(480, _dt(7, 0)), datetime(2026, 12, 7, 8, 0)
        )
        self.assertEqual(
            next_window_open(480, _dt(23, 30)), datetime(2026, 12, 8, 8, 0)
        )

    def test_inside_window_returns_next_opening(self):
        # Guard path (the caller only asks after a skip): inside the
        # window, the next opening is tomorrow's.
        self.assertEqual(
            next_window_open(480, _dt(10, 0)), datetime(2026, 12, 8, 8, 0)
        )
        self.assertEqual(
            next_window_open(1320, _dt(23, 0)), datetime(2026, 12, 8, 22, 0)
        )

    def test_exactly_at_start_is_inside(self):
        # Start is inclusive: 08:00 is inside, so the next opening is
        # tomorrow's.
        self.assertEqual(
            next_window_open(480, _dt(8, 0)), datetime(2026, 12, 8, 8, 0)
        )


def _store(tmp):
    return MemoryVectorStore(db_path=os.path.join(tmp, "db"))


def _row(store, job_id):
    with store._connect() as conn:
        row = conn.execute(
            "SELECT * FROM cron_jobs WHERE id = ?", (job_id,)
        ).fetchone()
    return dict(row) if row else None


def _runs(store, job_id):
    with store._connect() as conn:
        return [
            r["outcome"]
            for r in conn.execute(
                "SELECT outcome FROM cron_runs WHERE job_id = ?"
                " ORDER BY id",
                (job_id,),
            ).fetchall()
        ]


class TestDeferCronJob(unittest.TestCase):
    """Run 110 — store-level deferral (OpenClaw admissionDeferred)."""

    def test_claimed_one_shot_defers(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp)
            res = store.create_cron_job(
                "Once", "do it", "once", "2020-01-01 00:00"
            )
            jid = res["id"]
            due = store.poll_due_jobs()
            self.assertEqual(len(due), 1)
            self.assertEqual(_row(store, jid)["enabled"], 0)
            target = int(time.time() * 1000) + 3_600_000
            self.assertTrue(store.defer_cron_job(jid, target))
            job = _row(store, jid)
            self.assertEqual(job["enabled"], 1)
            self.assertEqual(job["next_run_at"], target)
            self.assertEqual(job["run_count"], 0)
            # Already at the target: a second deferral is a no-op.
            self.assertFalse(store.defer_cron_job(jid, target))

    def test_recurring_never_defers(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp)
            res = store.create_cron_job(
                "Ping", "ping", "interval", "1m"
            )
            jid, nxt = res["id"], res["nextRunAt"]
            target = int(time.time() * 1000) + 3_600_000
            self.assertFalse(store.defer_cron_job(jid, target))
            job = _row(store, jid)
            self.assertEqual(job["next_run_at"], nxt)
            self.assertEqual(job["enabled"], 1)

    def test_missing_job_or_bad_target(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp)
            res = store.create_cron_job(
                "Once", "do it", "once", "2020-01-01 00:00"
            )
            jid = res["id"]
            store.poll_due_jobs()
            target = int(time.time() * 1000) + 3_600_000
            self.assertFalse(store.defer_cron_job(999, target))
            self.assertFalse(store.defer_cron_job(jid, "soon"))
            self.assertFalse(store.defer_cron_job(jid, None))
            self.assertEqual(_row(store, jid)["enabled"], 0)

    def test_later_stored_time_is_not_pulled_back(self):
        # A row already moved later (a hand-edit, or a second
        # deferral) is never pulled back to an earlier time.
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp)
            res = store.create_cron_job(
                "Once", "do it", "once", "2020-01-01 00:00"
            )
            jid = res["id"]
            store.poll_due_jobs()
            target = int(time.time() * 1000) + 3_600_000
            with store._connect() as conn:
                conn.execute(
                    "UPDATE cron_jobs SET next_run_at = ? WHERE id = ?",
                    (target + 60_000, jid),
                )
            self.assertFalse(store.defer_cron_job(jid, target))
            self.assertEqual(_row(store, jid)["next_run_at"], target + 60_000)
            self.assertEqual(_row(store, jid)["enabled"], 0)


class TestSchedulerSkipDefersOneShot(unittest.TestCase):
    """Run 110 — a skipped one-shot fires at the next window opening."""

    def setUp(self):
        self._schedulers = []

    def tearDown(self):
        for sched in self._schedulers:
            try:
                sched.stop(timeout=2.0)
            except Exception:
                pass

    def test_once_skip_defers_and_refires(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp)
            res = store.create_cron_job(
                "Once", "do it", "once", "2020-01-01 00:00"
            )
            jid = res["id"]
            # Hand-edit the window on (creation would refuse a once
            # job whose clock time is outside it — the deferral case
            # is a poll that lands after the window closed).
            with store._connect() as conn:
                conn.execute(
                    "UPDATE cron_jobs SET active_hours = ? WHERE id = ?",
                    ("08:00-22:00", jid),
                )
            events = []
            fired = []
            sched = PcCronScheduler(
                store,
                lambda j: fired.append(j["id"]),
                poll_interval_sec=0.05,
                now_fn=lambda: _fdt(3, 0),
                on_event=lambda e, p: events.append((e, p)),
            )
            self._schedulers.append(sched)
            sched.start()
            time.sleep(0.6)
            sched.stop(timeout=2.0)
            expected = int(_fdt(8, 0).timestamp() * 1000)
            job = _row(store, jid)
            # Deferred, not consumed: enabled, moved to the opening,
            # budget untouched.
            self.assertEqual(job["enabled"], 1)
            self.assertEqual(job["next_run_at"], expected)
            self.assertEqual(job["run_count"], 0)
            self.assertEqual(_runs(store, jid), [SKIPPED_OUTSIDE_ACTIVE_HOURS])
            skipped = [p for e, p in events if e == CRON_JOB_SKIPPED]
            self.assertEqual(len(skipped), 1)
            self.assertEqual(skipped[0]["deferredTo"], expected)
            self.assertEqual(skipped[0]["reason"], "outside_active_hours")
            # And the deferred occurrence is claimable and fires.
            due = store.poll_due_jobs(now_ms=expected + 1000)
            self.assertEqual([d["id"] for d in due], [jid])
            self.assertTrue(sched._fire_job(due[0])["ran"])
            self.assertEqual(fired, [jid])
            self.assertEqual(_row(store, jid)["run_count"], 1)
            self.assertEqual(_row(store, jid)["enabled"], 0)

    def test_recurring_skip_does_not_defer(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp)
            res = store.create_cron_job(
                "Daily", "do it", "daily", "09:00",
                active_hours="08:00-22:00",
            )
            jid = res["id"]
            # Hand-edit the next run into the real past so the poll
            # claims it (a fresh daily 09:00 job is not due yet).
            with store._connect() as conn:
                conn.execute(
                    "UPDATE cron_jobs SET next_run_at = ? WHERE id = ?",
                    (int(time.time() * 1000) - 60_000, jid),
                )
            events = []
            sched = PcCronScheduler(
                store,
                lambda j: None,
                poll_interval_sec=0.05,
                now_fn=lambda: _fdt(3, 0),
                on_event=lambda e, p: events.append((e, p)),
            )
            self._schedulers.append(sched)
            sched.start()
            time.sleep(0.6)
            sched.stop(timeout=2.0)
            # Recurring: the poll already advanced next_run_at; the
            # skip defers nothing and the event carries no deferredTo.
            skipped = [p for e, p in events if e == CRON_JOB_SKIPPED]
            self.assertEqual(len(skipped), 1)
            self.assertNotIn("deferredTo", skipped[0])
            self.assertEqual(_runs(store, jid), [])


# --- Run 114: last_run_at means the last real fire --------------------
# OpenClaw stamps lastRunAtMs in recordTimerOutcome, when a run actually
# started (src/cron/service/timer-outcomes.ts:133) — a skipped or
# admission-deferred run never reaches it. Elora's poll claim used to
# stamp last_run_at for every claimed job, so a one-shot the
# active-hours gate skipped (and then deferred) looked "run" on its
# card (Run 105 limitation (91)). The claim stamps nothing any more;
# only a fire stamps — mark_cron_job_fired for a fresh fire, and
# stamp_cron_job_last_run for a retry fire (same occurrence, no spend).


class TestLastRunAtMeansActualFire(unittest.TestCase):
    """Run 114 — claim/skip/retire never stamp; only a fire does."""

    def setUp(self):
        self._schedulers = []

    def tearDown(self):
        for sched in self._schedulers:
            try:
                sched.stop(timeout=2.0)
            except Exception:
                pass

    def _sched(self, store, on_trigger, now_fn):
        sched = PcCronScheduler(
            store, on_trigger, poll_interval_sec=0.05, now_fn=now_fn,
        )
        self._schedulers.append(sched)
        return sched

    def test_poll_claim_leaves_last_run_at_unset_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp)
            res = store.create_cron_job(
                "Once", "do it", "once", "2020-01-01 00:00"
            )
            jid = res["id"]
            due = store.poll_due_jobs()
            self.assertEqual(len(due), 1)
            # Claimed (disabled) but never fired: no stamp.
            job = _row(store, jid)
            self.assertEqual(job["enabled"], 0)
            self.assertIsNone(job["last_run_at"])
            # The fire itself stamps.
            self.assertTrue(store.mark_cron_job_fired(jid))
            self.assertIsNotNone(_row(store, jid)["last_run_at"])

    def test_poll_claim_leaves_last_run_at_unset_recurring(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp)
            res = store.create_cron_job("Daily", "do it", "daily", "23:59")
            jid = res["id"]
            with store._connect() as conn:
                conn.execute(
                    "UPDATE cron_jobs SET next_run_at = ? WHERE id = ?",
                    (int(time.time() * 1000) - 60_000, jid),
                )
            before = _row(store, jid)["next_run_at"]
            due = store.poll_due_jobs()
            self.assertEqual(len(due), 1)
            # Claimed (next run advanced) but never fired: no stamp.
            job = _row(store, jid)
            self.assertGreater(job["next_run_at"], before)
            self.assertIsNone(job["last_run_at"])
            self.assertTrue(store.mark_cron_job_fired(jid))
            self.assertIsNotNone(_row(store, jid)["last_run_at"])

    def test_poll_claim_leaves_last_run_at_unset_retry(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp)
            res = store.create_cron_job("Daily", "do it", "daily", "23:59")
            jid = res["id"]
            now = int(time.time() * 1000)
            store.schedule_retry(jid, 5_000, now_ms=now)
            due = store.poll_due_jobs(now_ms=now + 5_000)
            self.assertEqual(len(due), 1)
            self.assertTrue(due[0]["is_retry"])
            # Claimed retry slot consumed, but the retry has not
            # fired yet: no stamp.
            job = _row(store, jid)
            self.assertIsNone(job["retry_at"])
            self.assertIsNone(job["last_run_at"])

    def test_defensive_retire_leaves_last_run_at_unset(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp)
            res = store.create_cron_job(
                "Spent", "do it", "daily", "23:59", max_runs=1
            )
            jid = res["id"]
            # Hand-edit a spent-but-enabled row with no stamp, the
            # shape the poll's defensive retire exists for.
            with store._connect() as conn:
                conn.execute(
                    "UPDATE cron_jobs SET run_count = 1, enabled = 1,"
                    " last_run_at = NULL, next_run_at = ? WHERE id = ?",
                    (int(time.time() * 1000) - 60_000, jid),
                )
            self.assertEqual(store.poll_due_jobs(), [])
            job = _row(store, jid)
            self.assertEqual(job["enabled"], 0)
            self.assertIsNone(job["last_run_at"])

    def test_retire_if_exhausted_leaves_last_run_at_unset(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp)
            res = store.create_cron_job(
                "Spent", "do it", "daily", "23:59", max_runs=1
            )
            jid = res["id"]
            self.assertTrue(store.mark_cron_job_fired(jid))
            # The fire stamped it and retired the job at once; put
            # it back in the state the settle-point retire exists
            # for — enabled with a spent budget (a pending retry
            # re-enabled it) — with the stamp cleared. The retire
            # must not re-stamp a run that never happened.
            with store._connect() as conn:
                conn.execute(
                    "UPDATE cron_jobs SET enabled = 1,"
                    " last_run_at = NULL WHERE id = ?",
                    (jid,),
                )
            self.assertTrue(store.retire_cron_job_if_exhausted(jid))
            self.assertIsNone(_row(store, jid)["last_run_at"])

    def test_stamp_method(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp)
            self.assertFalse(store.stamp_cron_job_last_run(99999))
            res = store.create_cron_job(
                "Once", "do it", "once", "2020-01-01 00:00"
            )
            jid = res["id"]
            self.assertIsNone(_row(store, jid)["last_run_at"])
            self.assertTrue(store.stamp_cron_job_last_run(jid, now_ms=12345))
            self.assertEqual(_row(store, jid)["last_run_at"], 12345)

    def test_deferred_one_shot_stamps_only_on_fire(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp)
            res = store.create_cron_job(
                "Once", "do it", "once", "2020-01-01 00:00"
            )
            jid = res["id"]
            with store._connect() as conn:
                conn.execute(
                    "UPDATE cron_jobs SET active_hours = ? WHERE id = ?",
                    ("08:00-22:00", jid),
                )
            fired = []
            sched = self._sched(
                store, lambda j: fired.append(j["id"]),
                now_fn=lambda: _fdt(3, 0),
            )
            sched.start()
            time.sleep(0.6)
            sched.stop(timeout=2.0)
            expected = int(_fdt(8, 0).timestamp() * 1000)
            job = _row(store, jid)
            # Deferred, not consumed — and never stamped: the job
            # has still not run.
            self.assertEqual(job["enabled"], 1)
            self.assertEqual(job["next_run_at"], expected)
            self.assertIsNone(job["last_run_at"])
            # The deferred occurrence fires — now it stamps.
            due = store.poll_due_jobs(now_ms=expected + 1000)
            self.assertEqual([d["id"] for d in due], [jid])
            self.assertIsNone(_row(store, jid)["last_run_at"])
            self.assertTrue(sched._fire_job(due[0])["ran"])
            self.assertEqual(fired, [jid])
            self.assertIsNotNone(_row(store, jid)["last_run_at"])

    def test_recurring_skip_leaves_last_run_at_unset(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp)
            res = store.create_cron_job(
                "Daily", "do it", "daily", "09:00",
                active_hours="08:00-22:00",
            )
            jid = res["id"]
            with store._connect() as conn:
                conn.execute(
                    "UPDATE cron_jobs SET next_run_at = ? WHERE id = ?",
                    (int(time.time() * 1000) - 60_000, jid),
                )
            sched = self._sched(
                store, lambda j: None, now_fn=lambda: _fdt(3, 0),
            )
            sched.start()
            time.sleep(0.6)
            sched.stop(timeout=2.0)
            # Skipped by the gate: next run advanced, no stamp.
            self.assertEqual(_runs(store, jid), [])
            self.assertIsNone(_row(store, jid)["last_run_at"])

    def test_retry_fire_stamps_last_run_at_without_spending(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp)
            res = store.create_cron_job(
                "Daily", "do it", "daily", "23:59", max_runs=5
            )
            jid = res["id"]
            now = int(time.time() * 1000)
            store.schedule_retry(jid, 5_000, now_ms=now)
            due = store.poll_due_jobs(now_ms=now + 5_000)
            self.assertEqual(len(due), 1)
            self.assertTrue(due[0]["is_retry"])
            self.assertIsNone(_row(store, jid)["last_run_at"])
            fired = []
            sched = self._sched(
                store, lambda j: fired.append(j["id"]),
                now_fn=lambda: _dt(10, 0),
            )
            self.assertTrue(sched._fire_job(due[0])["ran"])
            self.assertEqual(fired, [jid])
            # The retry ran, so it stamps — but spends no run.
            self.assertIsNotNone(_row(store, jid)["last_run_at"])
            self.assertEqual(_row(store, jid)["run_count"], 0)


class TestNextWindowOpenMs(unittest.TestCase):
    """Run 110 — scheduler helper: wall opening -> epoch ms, DST-safe."""

    def setUp(self):
        self._schedulers = []

    def tearDown(self):
        for sched in self._schedulers:
            try:
                sched.stop(timeout=2.0)
            except Exception:
                pass

    def _sched(self):
        sched = PcCronScheduler(
            _ScriptedStore([]), lambda j: None,
            now_fn=lambda: _dt(3, 0),
        )
        self._schedulers.append(sched)
        return sched

    def test_no_zone_uses_local_time(self):
        sched = self._sched()
        self.assertEqual(
            sched._next_window_open_ms((480, 1320), _dt(3, 0), None, 1),
            int(_dt(8, 0).timestamp() * 1000),
        )

    def test_zoned_opening(self):
        from zoneinfo import ZoneInfo

        from src.memory.cron_timezone import wall_to_epoch_ms

        sched = self._sched()
        ny = ZoneInfo("America/New_York")
        now_ny = datetime(2026, 12, 7, 3, 0, tzinfo=ny)
        self.assertEqual(
            sched._next_window_open_ms((480, 1320), now_ny, "America/New_York", 1),
            wall_to_epoch_ms(2026, 12, 7, 8, 0, ny),
        )

    def test_spring_forward_gap_tries_next_day(self):
        # 2026-03-08: 02:30 does not exist in America/New_York
        # (spring forward). A window opening at 02:30 defers to the
        # next day's 02:30, never to a wrong instant.
        from zoneinfo import ZoneInfo

        from src.memory.cron_timezone import wall_to_epoch_ms

        sched = self._sched()
        ny = ZoneInfo("America/New_York")
        now_ny = datetime(2026, 3, 8, 0, 30, tzinfo=ny)
        self.assertEqual(
            sched._next_window_open_ms((150, 210), now_ny, "America/New_York", 1),
            wall_to_epoch_ms(2026, 3, 9, 2, 30, ny),
        )

    def test_fall_back_opening_is_first_occurrence(self):
        # 2026-11-01: 01:30 happens twice in America/New_York; the
        # opening fires on the first (fold=0), like the schedule math.
        from zoneinfo import ZoneInfo

        from src.memory.cron_timezone import wall_to_epoch_ms

        sched = self._sched()
        ny = ZoneInfo("America/New_York")
        now_ny = datetime(2026, 11, 1, 0, 30, tzinfo=ny)
        self.assertEqual(
            sched._next_window_open_ms((90, 150), now_ny, "America/New_York", 1),
            wall_to_epoch_ms(2026, 11, 1, 1, 30, ny),
        )

    def test_uncomputable_opening_returns_none(self):
        # The wall->epoch conversion itself is broken: no crash, no
        # deferral — the skip keeps the old behaviour.
        from unittest import mock

        sched = self._sched()
        with mock.patch(
            "src.memory.cron_scheduler.wall_to_epoch_ms", return_value=None
        ):
            self.assertIsNone(
                sched._next_window_open_ms((480, 1320), _dt(3, 0), None, 1)
            )


if __name__ == "__main__":
    unittest.main()
