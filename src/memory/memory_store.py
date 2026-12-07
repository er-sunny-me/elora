from contextlib import contextmanager
import hashlib
import json
import logging
import math
import os
import re
import sqlite3
import threading
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta
from typing import Any, Callable, Dict, List, Optional, Tuple

import numpy as np

from src.intelligence.schema import backup_database_before_migration, ensure_intelligence_schema
from src.core.workspace_manager import get_workspace_paths
from src.memory.active_hours import (
    format_active_hours,
    is_minute_in_window,
    parse_active_hours,
)
from src.memory.cron_events import (
    CRON_JOB_CREATED,
    CRON_JOB_DELETED,
    CRON_JOB_UPDATED,
    job_event_payload,
)
from src.memory.cron_timezone import (
    normalize_timezone,
    resolve_timezone,
    wall_to_epoch_ms,
)
from src.memory.cron_max_runs import is_exhausted, normalize_max_runs
from src.memory.cron_stagger import (
    apply_stagger_to_next_run,
    normalize_stagger_ms,
    resolve_effective_stagger_ms,
    stable_stagger_offset_ms,
)

logger = logging.getLogger(__name__)

LEGACY_DB_PATH = os.path.join(os.path.expanduser("~"), ".gema_pc", "gema_memory.db")
LEGACY_ROSE_DB_PATH = os.path.join(os.path.expanduser("~"), ".rose_pc", "rose_memory.db")
DEFAULT_DB_PATH = get_workspace_paths()["db_path"]
LOCAL_VECTOR_DIM = 256


def compute_local_vector(text: str, dim: int = LOCAL_VECTOR_DIM) -> List[float]:
    """Deterministic semantic-ish n-gram + word hash vector (works 100% offline)."""
    vec = np.zeros(dim, dtype=np.float32)
    cleaned = re.sub(r"[^\w\s]", " ", text.lower()).strip()
    if not cleaned:
        return vec.tolist()

    tokens = cleaned.split()
    for tok in tokens:
        idx = int.from_bytes(hashlib.blake2b(tok.encode("utf-8"), digest_size=4).digest(), "little") % dim
        vec[idx] += 2.0
        if len(tok) >= 3:
            for i in range(len(tok) - 2):
                tri = tok[i : i + 3]
                tidx = int.from_bytes(hashlib.blake2b(tri.encode("utf-8"), digest_size=4).digest(), "little") % dim
                vec[tidx] += 0.7

    norm = float(np.linalg.norm(vec))
    if norm > 0:
        vec /= norm
    return vec.tolist()


def compute_gemini_embedding(text: str, api_key: str) -> Optional[List[float]]:
    key = api_key.strip()
    if not key or not text.strip():
        return None
    try:
        url = (
            "https://generativelanguage.googleapis.com/v1beta/models/"
            f"gemini-embedding-001:embedContent?key={urllib.parse.quote(key)}"
        )
        body = json.dumps(
            {
                "model": "models/gemini-embedding-001",
                "content": {"parts": [{"text": text[:4000]}]},
            }
        ).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=body,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=8) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        vals = data.get("embedding", {}).get("values")
        if isinstance(vals, list) and vals:
            arr = np.array(vals, dtype=np.float32)
            norm = float(np.linalg.norm(arr))
            if norm > 0:
                arr /= norm
            return arr.tolist()
    except Exception:
        return None
    return None


def cosine_similarity(a: List[float], b: List[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    va = np.array(a, dtype=np.float32)
    vb = np.array(b, dtype=np.float32)
    denom = float(np.linalg.norm(va) * np.linalg.norm(vb))
    if denom <= 1e-9:
        return 0.0
    return float(np.dot(va, vb) / denom)


def _normalize_memory_text(text: str) -> str:
    """Canonical form for dedup: lowercase, punctuation/whitespace collapsed."""
    return re.sub(r"\s+", " ", re.sub(r"[^\w\s]", " ", text.lower())).strip()


def _recency_bonus(created_at_ms: int, now_ms: int, half_life_days: float = 90.0) -> float:
    """Small freshness bonus (max +0.08) decaying with a 90-day half-life.

    Recall should prefer recent memories when relevance is otherwise tied,
    without letting age override semantic match or importance.
    """
    age_days = max(0.0, (now_ms - created_at_ms) / 86400000.0)
    return 0.08 / (1.0 + age_days / half_life_days)


def _effective_importance(importance: int, last_touch_ms: int, now_ms: int,
                          half_life_days: float = 180.0) -> float:
    """A memory's ranking importance, decayed by time since its last touch.

    The stored importance is the fact's peak: the effective value halves
    every ``half_life_days`` without a touch (a recall, or a re-save of the
    same fact). Fresh memories keep their full importance; importance 1
    stays 1; an old untouched importance-5 fact decays to the level of a
    fresh importance-3 one after one half-life. Use it or lose it — the
    fact itself is never deleted by this, only its ranking weight fades.
    """
    age_days = max(0.0, (now_ms - last_touch_ms) / 86400000.0)
    return 1 + (max(1, min(5, int(importance))) - 1) * (0.5 ** (age_days / half_life_days))


# Near-duplicate threshold on the local (offline) vector. 0.93 is high on
# purpose: same fact reworded slightly should merge, distinct facts must not.
DEDUP_SIMILARITY = 0.93


def _match_cron_field(field: str, value: int) -> bool:
    field = field.strip()
    if field == "*":
        return True
    for part in field.split(","):
        part = part.strip()
        if part.startswith("*/"):
            step = max(1, int(part[2:]))
            if value % step == 0:
                return True
        elif "-" in part:
            lo, hi = part.split("-", 1)
            if int(lo) <= value <= int(hi):
                return True
        elif part.isdigit() and int(part) == value:
            return True
    return False


def _normalize_schedule_type(schedule_type: str) -> str:
    st = schedule_type.strip().lower()
    if st in ("relative", "delay", "timer", "after", "one_time", "onetime"):
        return "once"
    if st == "every":
        return "interval"
    return st


def _compute_next_run_ms_plain(
    schedule_type: str,
    schedule_value: str,
    now_ms: Optional[int] = None,
    timezone: Optional[str] = None,
) -> int:
    """Next occurrence of a schedule, as epoch ms, WITHOUT stagger.

    This is the plain wall-clock math; :func:`compute_next_run_ms`
    wraps it and applies the schedule-level stagger (Run 84) for
    recurring top-of-hour jobs that carry a job id.

    ``timezone`` is the job's IANA zone (Run 82, OpenClaw cron ``tz``):
    daily / once-clock / once-ISO / cron wall clocks are read in that zone
    (``"09:00"`` in ``Asia/Kolkata`` is 09:00 IST, i.e. 03:30 UTC), while
    interval schedules are durations and ignore it. ``None`` means PC
    local time, exactly as before. A wall time that does not exist
    (spring-forward gap) is skipped — daily moves to the next day, cron
    skips that minute, and a one-time ISO time is refused.
    """
    now_s = (now_ms or int(time.time() * 1000)) / 1000.0
    tz = resolve_timezone(timezone)
    now_dt = datetime.fromtimestamp(now_s, tz=tz) if tz is not None else datetime.fromtimestamp(now_s)
    st = _normalize_schedule_type(schedule_type)
    sv = schedule_value.strip()
    dur_re = re.compile(
        r"^(?:(?:in|after|every)\s+)?(\d+)\s*(s|sec|secs|second|seconds|m|min|mins|minute|minutes|h|hr|hrs|hour|hours|d|day|days)?$",
        re.IGNORECASE,
    )

    if st == "interval":
        m = dur_re.match(sv)
        if not m:
            raise ValueError(f"Invalid interval: {sv}")
        n = int(m.group(1))
        unit = (m.group(2) or "m")[0].lower()
        mult = {"s": 1, "m": 60, "h": 3600, "d": 86400}[unit]
        return int((now_s + max(5, n * mult)) * 1000)

    if st == "daily":
        # e.g. "08:30" or "21:15"
        m = re.match(r"^(\d{1,2}):(\d{2})$", sv)
        if not m:
            raise ValueError(f"Invalid daily time (expected HH:MM): {sv}")
        hh, mm = int(m.group(1)), int(m.group(2))
        candidate = now_dt.replace(hour=hh, minute=mm, second=0, microsecond=0)
        if candidate <= now_dt:
            candidate += timedelta(days=1)
        # A nonexistent wall time (DST gap) never fires at the wrong
        # instant: skip to the next day's same wall time (at most a few
        # days; the gap is a single day).
        for _ in range(4):
            nxt = wall_to_epoch_ms(
                candidate.year, candidate.month, candidate.day, hh, mm, tz
            )
            if nxt is not None:
                return nxt
            candidate += timedelta(days=1)
        raise ValueError(f"Invalid daily time (no such wall time near {sv!r}): {sv}")

    if st == "once":
        # Supports relative ("10m", "2 minutes", "in 15m") or ISO/datetime ("2026-12-03 19:30") or "HH:MM"
        rel = dur_re.match(sv)
        if rel and rel.group(2):
            n = int(rel.group(1))
            u = rel.group(2)[0].lower()
            mult = {"s": 1, "m": 60, "h": 3600, "d": 86400}[u]
            return int((now_s + max(2, n * mult)) * 1000)
        hm = re.match(r"^(\d{1,2}):(\d{2})$", sv)
        if hm:
            hh, mm = int(hm.group(1)), int(hm.group(2))
            candidate = now_dt.replace(hour=hh, minute=mm, second=0, microsecond=0)
            if candidate <= now_dt:
                candidate += timedelta(days=1)
            for _ in range(4):
                nxt = wall_to_epoch_ms(
                    candidate.year, candidate.month, candidate.day, hh, mm, tz
                )
                if nxt is not None:
                    return nxt
                candidate += timedelta(days=1)
            raise ValueError(f"Invalid one-time schedule (no such wall time near {sv!r}): {sv}")
        for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M", "%Y-%m-%d %H:%M:%S"):
            try:
                dt = datetime.strptime(sv, fmt)
            except ValueError:
                continue
            # A naive ISO time is read in the job's zone (local time when
            # no zone is set, as before). A nonexistent wall time is
            # refused rather than silently firing at the wrong instant.
            nxt = wall_to_epoch_ms(dt.year, dt.month, dt.day, dt.hour, dt.minute, tz)
            if nxt is None:
                raise ValueError(f"Invalid one-time schedule (no such wall time): {sv}")
            return nxt
        raise ValueError(f"Invalid one-time schedule: {sv}")

    if st == "cron":
        parts = sv.split()
        if len(parts) != 5:
            raise ValueError(f"Cron must have 5 fields (min hour dom mon dow): {sv}")
        m_f, h_f, dom_f, mon_f, dow_f = parts
        candidate = now_dt.replace(second=0, microsecond=0) + timedelta(minutes=1)
        for _ in range(60 * 24 * 35):  # search up to 35 days ahead
            py_dow = (candidate.weekday() + 1) % 7  # 0=Sunday..6=Saturday
            if (
                _match_cron_field(m_f, candidate.minute)
                and _match_cron_field(h_f, candidate.hour)
                and _match_cron_field(dom_f, candidate.day)
                and _match_cron_field(mon_f, candidate.month)
                and _match_cron_field(dow_f, py_dow)
            ):
                nxt = wall_to_epoch_ms(
                    candidate.year, candidate.month, candidate.day,
                    candidate.hour, candidate.minute, tz,
                )
                if nxt is not None:
                    return nxt
            candidate += timedelta(minutes=1)
        raise ValueError(f"No cron match within 35 days: {sv}")

    raise ValueError(f"Unknown schedule_type: {schedule_type}")


def compute_next_run_ms(
    schedule_type: str,
    schedule_value: str,
    now_ms: Optional[int] = None,
    timezone: Optional[str] = None,
    job_id: Any = None,
    stagger_ms: Any = None,
) -> int:
    """Next occurrence of a schedule, as epoch ms (stagger-aware).

    ``timezone`` is the job's IANA zone (Run 82, OpenClaw cron ``tz``):
    daily / once-clock / once-ISO / cron wall clocks are read in that zone
    (``"09:00"`` in ``Asia/Kolkata`` is 09:00 IST, i.e. 03:30 UTC), while
    interval schedules are durations and ignore it. ``None`` means PC
    local time, exactly as before. A wall time that does not exist
    (spring-forward gap) is skipped — daily moves to the next day, cron
    skips that minute, and a one-time ISO time is refused.

    ``job_id`` + ``stagger_ms`` apply the schedule-level stagger (Run 84,
    OpenClaw ``src/cron/stagger.ts`` + ``jobs-scheduling.ts``): a
    recurring top-of-hour schedule (cron minute ``"0"``, or daily
    ``"HH:00"``) fires at its base time plus a deterministic per-job
    offset inside the stagger window (default 5 min, explicit
    ``stagger_ms`` overrides, ``0`` = exact). Without a job id there is
    no stable offset to compute, so the plain time is returned — this is
    the creation-time case, where the id does not exist yet and the
    caller recomputes after the INSERT. ``once`` and ``interval``
    schedules never stagger.
    """
    st = _normalize_schedule_type(schedule_type)
    if st in ("cron", "daily") and job_id is not None:
        window = resolve_effective_stagger_ms(st, schedule_value, stagger_ms)
        if window > 0:
            offset = stable_stagger_offset_ms(job_id, window)
            if offset > 0:
                now = now_ms if now_ms is not None else int(time.time() * 1000)
                tz = timezone
                return apply_stagger_to_next_run(
                    lambda cursor_ms: _compute_next_run_ms_plain(
                        st, schedule_value, cursor_ms, timezone=tz
                    ),
                    now,
                    offset,
                )
    return _compute_next_run_ms_plain(schedule_type, schedule_value, now_ms, timezone)


def can_schedule_reach_active_hours(
    schedule_type: str,
    schedule_value: str,
    start_min: int,
    end_min: int,
    now_ms: Optional[int] = None,
    timezone: Optional[str] = None,
    stagger_ms: Any = None,
) -> bool:
    """Can this schedule EVER fire inside the active-hours window?

    Creation-time guard (OpenClaw's ``canCronScheduleReachActiveHours``,
    adapted to Elora's schedule kinds): refuse a job whose occurrences
    can never land inside its window, instead of creating a job that
    silently never fires. Days (dom/mon/dow) only remove days, never add
    clock slots, so only the clock pattern matters.

    The window is read in the job's timezone (Run 82): daily / once /
    cron wall clocks ARE the job's wall clock, so those branches need no
    conversion; the interval branch simulates occurrences, so its
    minute-of-day is computed in the job's zone.

    A staggered job (Run 84) is checked on its real fire range, not
    just its authored clock time: a recurring top-of-hour schedule
    fires at its authored slot plus a per-job offset of up to
    ``stagger_ms`` (default 5 min), so the check looks at every minute
    from the slot up to the slot plus ``(stagger_ms - 1) // 60000``
    minutes. A daily 09:00 job with a 09:02-09:05 window can fire
    (its slot lands at 09:00-09:04), but a daily 03:00 job with an
    08:00-22:00 window still cannot (03:00-03:04 never lands inside)
    and is still refused — the Run 80 guard keeps its teeth. ``once``
    and ``interval`` schedules never stagger, so their branches are
    unchanged.

    - daily / once-with-a-clock-time: that one clock time must be inside.
    - once relative ("in 10m"): True — it fires once, soon; the
      scheduler's fire-time check decides.
    - interval: simulate occurrences from the first run (anchor = creation
      time) for one full phase cycle — the minute-of-day repeats every
      86400000/gcd(period, 86400000) steps, at most 17280 (the interval is
      at least 5s), so the loop is bounded and exact. Note the poll loop
      advances from poll time, not a fixed anchor, so phase can drift by
      seconds per occurrence — this is a creation-time guard, not a
      guarantee.
    - cron: any (hour, minute) slot of the expression inside the window.
    """
    st = _normalize_schedule_type(schedule_type)
    sv = schedule_value.strip()
    now = now_ms or int(time.time() * 1000)

    # Stagger reach (Run 84): a staggered top-of-hour schedule fires
    # anywhere from its authored slot up to this many minutes past it
    # (offset < stagger_ms, so the last reachable minute is the slot
    # plus (stagger_ms - 1) // 60000). Zero when the schedule does not
    # stagger — the branches below then behave exactly as before.
    extra_min = 0
    if st in ("cron", "daily"):
        window_ms = resolve_effective_stagger_ms(st, sv, stagger_ms)
        if window_ms > 0:
            extra_min = (window_ms - 1) // 60000

    def _slot_reaches(slot_min: int) -> bool:
        # Any minute the staggered fire can land on, wrapping past
        # midnight, inside the window?
        return any(
            is_minute_in_window((slot_min + d) % 1440, start_min, end_min)
            for d in range(extra_min + 1)
        )

    if st == "daily":
        m = re.match(r"^(\d{1,2}):(\d{2})$", sv)
        if not m:
            raise ValueError(f"Invalid daily time (expected HH:MM): {sv}")
        hh, mm = int(m.group(1)), int(m.group(2))
        if hh > 23 or mm > 59:
            raise ValueError(f"Invalid daily time (expected HH:MM): {sv}")
        return _slot_reaches(hh * 60 + mm)

    if st == "once":
        dur_re = re.compile(
            r"^(?:(?:in|after|every)\s+)?(\d+)\s*(s|sec|secs|second|seconds|m|min|mins|minute|minutes|h|hr|hrs|hour|hours|d|day|days)?$",
            re.IGNORECASE,
        )
        rel = dur_re.match(sv)
        if rel and rel.group(2):
            return True
        hm = re.match(r"^(\d{1,2}):(\d{2})$", sv)
        if hm:
            hh, mm = int(hm.group(1)), int(hm.group(2))
            if hh > 23 or mm > 59:
                raise ValueError(f"Invalid one-time schedule: {sv}")
            return is_minute_in_window(hh * 60 + mm, start_min, end_min)
        for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M", "%Y-%m-%d %H:%M:%S"):
            try:
                dt = datetime.strptime(sv, fmt)
                return is_minute_in_window(dt.hour * 60 + dt.minute, start_min, end_min)
            except ValueError:
                pass
        raise ValueError(f"Invalid one-time schedule: {sv}")

    if st == "interval":
        first = compute_next_run_ms("interval", sv, now)
        period_ms = first - now
        # Minute-of-day repeats every 86400000/gcd(period, day) steps;
        # that cycle is at most 17280 (period >= 5s), so this is bounded
        # and sees every minute-of-day the job can ever hit — including
        # whole-day multiples, whose every occurrence shares one clock time.
        # The minute-of-day is read in the job's timezone (Run 82): an
        # interval anchored at 03:00 UTC is 08:30 in Asia/Kolkata.
        tz = resolve_timezone(timezone)
        cycle = 86400000 // math.gcd(period_ms, 86400000)
        t = first
        for _ in range(min(cycle, 20000)):
            dt = (
                datetime.fromtimestamp(t / 1000.0, tz=tz)
                if tz is not None
                else datetime.fromtimestamp(t / 1000.0)
            )
            if is_minute_in_window(dt.hour * 60 + dt.minute, start_min, end_min):
                return True
            t += period_ms
        return False

    if st == "cron":
        parts = sv.split()
        if len(parts) != 5:
            raise ValueError(f"Cron must have 5 fields (min hour dom mon dow): {sv}")
        m_f, h_f = parts[0], parts[1]
        for h in range(24):
            if not _match_cron_field(h_f, h):
                continue
            for minute in range(60):
                if _match_cron_field(m_f, minute) and _slot_reaches(h * 60 + minute):
                    return True
        return False

    raise ValueError(f"Unknown schedule_type: {schedule_type}")


class MemoryVectorStore:
    def __init__(self, db_path: Optional[str] = None, api_key_getter=None,
                 on_event: Optional[Callable[[str, Dict[str, Any]], None]] = None):
        self.db_path = db_path if db_path is not None else get_workspace_paths()["db_path"]
        self.api_key_getter = api_key_getter or (lambda: "")
        self._lock = threading.RLock()
        self.intelligence_engine: Any = None
        # Called (best-effort) with (event, payload) for every cron job
        # CRUD event — created / updated / deleted (Run 86). The app
        # wires this to the hook registry's fire-and-forget dispatch,
        # like the scheduler's on_event (Run 85); the store never
        # imports the registry itself, this stays a plain callback.
        # None (the default) means the store behaves exactly as before.
        self.on_event = on_event
        parent = os.path.dirname(os.path.abspath(self.db_path))
        if parent:
            os.makedirs(parent, exist_ok=True)
        self._init_db()

    def _emit_cron_event(self, event: str, payload: Dict[str, Any]) -> None:
        """Fire one cron CRUD event at ``on_event``; never raises.

        A throwing event sink must not fail a create/toggle/delete
        that already committed — the event is a side channel, the row
        in cron_jobs is the record of truth. Emits always happen
        after the write has committed and outside ``self._lock``, so a
        slow sink can never hold the store lock.
        """
        if self.on_event is None:
            return
        try:
            self.on_event(event, payload)
        except Exception:
            logger.exception(
                "cron CRUD event %r failed (job id=%s); continuing",
                event,
                payload.get("jobId"),
            )

    @contextmanager
    def _connect(self):
        conn = sqlite3.connect(self.db_path, timeout=15.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA busy_timeout = 5000")
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _init_db(self) -> None:
        with self._lock, self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS memories (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    category TEXT NOT NULL DEFAULT 'fact',
                    content TEXT NOT NULL,
                    tags TEXT NOT NULL DEFAULT '',
                    importance INTEGER NOT NULL DEFAULT 3,
                    local_vec TEXT NOT NULL,
                    api_vec TEXT,
                    created_at INTEGER NOT NULL,
                    updated_at INTEGER NOT NULL,
                    last_accessed_at INTEGER
                );
                CREATE TABLE IF NOT EXISTS user_profile (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL,
                    updated_at INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS cron_jobs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    title TEXT NOT NULL,
                    instruction TEXT NOT NULL,
                    schedule_type TEXT NOT NULL,
                    schedule_value TEXT NOT NULL,
                    next_run_at INTEGER NOT NULL,
                    last_run_at INTEGER,
                    enabled INTEGER NOT NULL DEFAULT 1,
                    auto_execute INTEGER NOT NULL DEFAULT 0,
                    action_type TEXT NOT NULL DEFAULT 'agent',
                    action_target TEXT NOT NULL DEFAULT '',
                    active_hours TEXT,
                    timezone TEXT,
                    stagger_ms INTEGER,
                    max_runs INTEGER,
                    run_count INTEGER NOT NULL DEFAULT 0,
                    created_at INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS cron_runs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    job_id INTEGER NOT NULL,
                    started_at INTEGER NOT NULL,
                    outcome TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS cron_runs_job ON cron_runs(job_id, id);
                CREATE TABLE IF NOT EXISTS cron_manual_runs (
                    run_id TEXT PRIMARY KEY,
                    job_id INTEGER NOT NULL,
                    status TEXT NOT NULL,
                    result_json TEXT,
                    created_at INTEGER NOT NULL,
                    finished_at INTEGER
                );
                CREATE INDEX IF NOT EXISTS cron_manual_runs_created
                    ON cron_manual_runs(created_at, run_id);
                CREATE TABLE IF NOT EXISTS task_runs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT NOT NULL,
                    state TEXT NOT NULL, started_at INTEGER NOT NULL, summary TEXT NOT NULL DEFAULT '',
                    steps TEXT NOT NULL DEFAULT '[]'
                );
                CREATE TABLE IF NOT EXISTS multi_agent_runs (
                    run_id TEXT PRIMARY KEY,
                    objective TEXT NOT NULL,
                    mode TEXT NOT NULL DEFAULT 'auto',
                    status TEXT NOT NULL DEFAULT 'queued',
                    decision_json TEXT NOT NULL DEFAULT '{}',
                    tasks_json TEXT NOT NULL DEFAULT '[]',
                    result_json TEXT NOT NULL DEFAULT '{}',
                    created_at INTEGER NOT NULL,
                    updated_at INTEGER NOT NULL
                );
                """
            )
            for col, default in (("action_type", "'agent'"), ("action_target", "''")):
                try:
                    conn.execute(f"ALTER TABLE cron_jobs ADD COLUMN {col} TEXT NOT NULL DEFAULT {default}")
                except sqlite3.OperationalError:
                    pass
            # Active-hours window (Run 80, OpenClaw cron activeHours):
            # nullable TEXT "HH:MM-HH:MM"; NULL = no restriction. Pre-existing
            # DBs gain the column with no data loss; old rows stay unrestricted.
            try:
                conn.execute("ALTER TABLE cron_jobs ADD COLUMN active_hours TEXT")
            except sqlite3.OperationalError:
                pass
            # Per-job timezone (Run 82, OpenClaw cron tz / activeHours.timezone):
            # nullable TEXT IANA name; NULL = PC local time (old behaviour).
            # Pre-existing DBs gain the column with no data loss.
            try:
                conn.execute("ALTER TABLE cron_jobs ADD COLUMN timezone TEXT")
            except sqlite3.OperationalError:
                pass
            # Schedule-level stagger window (Run 84, OpenClaw cron
            # staggerMs): nullable INTEGER milliseconds; NULL = no
            # explicit window, so the default applies (5 min for
            # recurring top-of-hour schedules, 0 otherwise); 0 = fire
            # exactly on schedule. Pre-existing DBs gain the column
            # with no data loss; old rows stay NULL (default behaviour).
            try:
                conn.execute("ALTER TABLE cron_jobs ADD COLUMN stagger_ms INTEGER")
            except sqlite3.OperationalError:
                pass
            # Retry state (Run 81, OpenClaw cron retry-hint): how many times
            # the current occurrence already failed, and when its next retry
            # is due (ms epoch, NULL = no retry pending). Pre-existing DBs
            # gain the columns with no data loss; old rows start at 0/NULL.
            try:
                conn.execute(
                    "ALTER TABLE cron_jobs ADD COLUMN retry_count INTEGER NOT NULL DEFAULT 0"
                )
            except sqlite3.OperationalError:
                pass
            try:
                conn.execute("ALTER TABLE cron_jobs ADD COLUMN retry_at INTEGER")
            except sqlite3.OperationalError:
                pass
            # Run budget (Run 105, OpenClaw cron maxRuns 1–100):
            # nullable INTEGER cap on fires (NULL = unlimited, the old
            # behaviour — pre-existing rows stay unlimited) and the
            # spent count (starts 0). Pre-existing DBs gain the columns
            # with no data loss.
            try:
                conn.execute("ALTER TABLE cron_jobs ADD COLUMN max_runs INTEGER")
            except sqlite3.OperationalError:
                pass
            try:
                conn.execute(
                    "ALTER TABLE cron_jobs ADD COLUMN run_count INTEGER NOT NULL DEFAULT 0"
                )
            except sqlite3.OperationalError:
                pass
            # Last-touch tracking (recall decay): pre-existing DBs gain the
            # column with no data loss; backfill from updated_at so old rows
            # decay from their last save, not from epoch.
            try:
                conn.execute("ALTER TABLE memories ADD COLUMN last_accessed_at INTEGER")
            except sqlite3.OperationalError:
                pass
            conn.execute(
                "UPDATE memories SET last_accessed_at = updated_at "
                "WHERE last_accessed_at IS NULL"
            )
            # Safe additive upgrade: backup existing DB once before first intelligence migration
            try:
                has_mig = conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name='schema_migrations'"
                ).fetchone()
                if not has_mig:
                    backup_database_before_migration(self.db_path)
            except Exception:
                pass
            ensure_intelligence_schema(conn)

    def create_task(self, title: str) -> int:
        with self._lock, self._connect() as conn:
            task_id = conn.execute(
                "INSERT INTO task_runs(title,state,started_at) VALUES (?, 'queued', ?)",
                (title[:160], int(time.time() * 1000)),
            ).lastrowid
            conn.execute("""DELETE FROM task_runs WHERE state NOT IN ('queued','running')
                            AND id NOT IN (SELECT id FROM task_runs ORDER BY id DESC LIMIT 50)""")
            return int(task_id)

    def update_task(self, task_id: int, state: str, summary: str = "") -> None:
        with self._lock, self._connect() as conn:
            conn.execute("UPDATE task_runs SET state=?, summary=? WHERE id=?",
                         (state, summary[:1200], task_id))

    def add_task_step(
        self,
        task_id: int,
        name: str,
        outcome: str,
        command: Optional[str] = None,
        output: Optional[str] = None,
        exit_code: Optional[int] = None,
        duration_ms: Optional[int] = None,
    ) -> None:
        step: Dict[str, Any] = {"tool": name, "outcome": outcome}
        if command:
            step["command"] = str(command)[:500]
        if output:
            step["output"] = str(output)[:1500]
        if exit_code is not None:
            step["exitCode"] = int(exit_code)
        if duration_ms is not None:
            step["durationMs"] = int(duration_ms)
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT steps FROM task_runs WHERE id=?", (task_id,)).fetchone()
            if row is None:
                return
            steps = json.loads(row["steps"])
            steps.append(step)
            conn.execute("UPDATE task_runs SET steps=? WHERE id=?", (json.dumps(steps[-60:]), task_id))

    def list_tasks(self):
        with self._lock, self._connect() as conn:
            rows = conn.execute("SELECT * FROM task_runs ORDER BY id DESC LIMIT 50").fetchall()
        return [{**dict(row), "steps": json.loads(row["steps"])} for row in rows]

    def interrupt_unfinished_tasks(self):
        with self._lock, self._connect() as conn:
            conn.execute("""UPDATE task_runs SET state='interrupted',
                         summary='Backend restarted before the task finished.'
                         WHERE state IN ('queued','running')""")

    def clear_finished_tasks(self):
        with self._lock, self._connect() as conn:
            conn.execute("DELETE FROM task_runs WHERE state NOT IN ('queued','running')")

    def save_multi_agent_run(self, record: Dict[str, Any]) -> None:
        now_ms = int(time.time() * 1000)
        run_id = str(record.get("runId") or "")
        if not run_id:
            return
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO multi_agent_runs(
                    run_id, objective, mode, status, decision_json, tasks_json, result_json, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(run_id) DO UPDATE SET
                    status=excluded.status,
                    decision_json=excluded.decision_json,
                    tasks_json=excluded.tasks_json,
                    result_json=excluded.result_json,
                    updated_at=excluded.updated_at
                """,
                (
                    run_id,
                    str(record.get("objective") or "")[:400],
                    str(record.get("mode") or "auto"),
                    str(record.get("status") or "queued"),
                    json.dumps(record.get("decision") or {}, ensure_ascii=False, default=str),
                    json.dumps(record.get("tasks") or [], ensure_ascii=False, default=str),
                    json.dumps(record.get("result") or {}, ensure_ascii=False, default=str),
                    int(record.get("createdAt") or now_ms),
                    now_ms,
                ),
            )
            conn.execute(
                """DELETE FROM multi_agent_runs WHERE status NOT IN ('queued','running','planning')
                   AND run_id NOT IN (SELECT run_id FROM multi_agent_runs ORDER BY updated_at DESC LIMIT 40)"""
            )

    def get_multi_agent_run(self, run_id: str) -> Optional[Dict[str, Any]]:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM multi_agent_runs WHERE run_id=?", (run_id,)).fetchone()
        if row is None:
            return None
        return self._decode_multi_agent_row(row)

    def list_multi_agent_runs(self, limit: int = 20) -> List[Dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM multi_agent_runs ORDER BY updated_at DESC LIMIT ?", (max(1, min(100, int(limit))),)
            ).fetchall()
        return [self._decode_multi_agent_row(r) for r in rows]

    @staticmethod
    def _decode_multi_agent_row(row: sqlite3.Row) -> Dict[str, Any]:
        def _loads(s: str, default: Any) -> Any:
            try:
                return json.loads(s)
            except Exception:
                return default
        return {
            "runId": row["run_id"],
            "objective": row["objective"],
            "mode": row["mode"],
            "status": row["status"],
            "decision": _loads(row["decision_json"], {}),
            "tasks": _loads(row["tasks_json"], []),
            "result": _loads(row["result_json"], {}),
            "createdAt": row["created_at"],
            "updatedAt": row["updated_at"],
        }

    def _find_duplicate(self, conn, category: str, clean: str, local_vec: List[float]) -> Optional[Dict[str, Any]]:
        """Return an existing memory that is the same fact, or None.

        Exact match on normalized text first (cheap), then near-duplicate on
        the local vector within the same category. Cross-category matches do
        not count: the same words can mean different things as a fact vs a
        preference.
        """
        norm = _normalize_memory_text(clean)
        rows = conn.execute(
            "SELECT id, content, importance, local_vec FROM memories WHERE lower(category) = lower(?)",
            (category,),
        ).fetchall()
        for r in rows:
            if _normalize_memory_text(r["content"]) == norm:
                return {"id": r["id"], "importance": r["importance"], "reason": "exact"}
        for r in rows:
            try:
                other_vec = json.loads(r["local_vec"])
            except Exception:
                continue
            if cosine_similarity(local_vec, other_vec) >= DEDUP_SIMILARITY:
                return {"id": r["id"], "importance": r["importance"], "reason": "near-duplicate"}
        return None

    # ---- Vector Memories ----
    def save_memory(
        self,
        content: str,
        category: str = "fact",
        importance: int = 3,
        tags: str = "",
        use_api_embedding: bool = True,
    ) -> Dict[str, Any]:
        now_ms = int(time.time() * 1000)
        clean = content.strip()
        if not clean:
            return {"ok": False, "error": "Empty memory content"}

        local_vec = compute_local_vector(clean + " " + tags)
        api_vec = None
        if use_api_embedding:
            key = self.api_key_getter() or ""
            if key:
                api_vec = compute_gemini_embedding(clean, key)

        category = category.strip() or "fact"
        importance = max(1, min(5, int(importance)))
        with self._lock, self._connect() as conn:
            dup = self._find_duplicate(conn, category, clean, local_vec)
            if dup is not None:
                # Same fact again: refresh it instead of storing a second copy.
                # Re-saving is a touch: the fact was just re-confirmed, so its
                # decay clock restarts alongside updated_at.
                conn.execute(
                    "UPDATE memories SET updated_at = ?, last_accessed_at = ?, importance = MAX(importance, ?) WHERE id = ?",
                    (now_ms, now_ms, importance, dup["id"]),
                )
                return {
                    "ok": True,
                    "id": int(dup["id"]),
                    "category": category,
                    "deduped": True,
                    "dedupReason": dup["reason"],
                    "hasCloudVector": False,
                }
            cur = conn.execute(
                """
                INSERT INTO memories (category, content, tags, importance, local_vec, api_vec, created_at, updated_at, last_accessed_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    category,
                    clean,
                    tags.strip(),
                    importance,
                    json.dumps(local_vec),
                    json.dumps(api_vec) if api_vec else None,
                    now_ms,
                    now_ms,
                    now_ms,
                ),
            )
            mem_id = cur.lastrowid
        if self.intelligence_engine is not None:
            try:
                self.intelligence_engine.observe(
                    source="save_memory",
                    content=clean,
                    domain=category.strip() or "general",
                    memory_id=int(mem_id),
                    metadata={"tags": tags.strip(), "importance": importance},
                )
            except Exception:
                pass
        return {
            "ok": True,
            "id": mem_id,
            "category": category,
            "hasCloudVector": api_vec is not None,
        }

    def search_memories(
        self,
        query: str,
        category: Optional[str] = None,
        limit: int = 8,
        use_api_embedding: bool = True,
    ) -> List[Dict[str, Any]]:
        q = query.strip()
        q_local = compute_local_vector(q)
        q_api = None
        if use_api_embedding and q:
            key = self.api_key_getter() or ""
            if key:
                q_api = compute_gemini_embedding(q, key)

        sql = "SELECT * FROM memories"
        params: Tuple[Any, ...] = ()
        if category and category.strip():
            sql += " WHERE lower(category) = lower(?)"
            params = (category.strip(),)

        with self._lock, self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()

        q_words = {w for w in re.findall(r"\w+", q.lower()) if len(w) >= 2}
        scored: List[Tuple[float, Dict[str, Any]]] = []
        for r in rows:
            content = r["content"]
            # Only parse the (long) API embedding when it will actually be
            # used: this loop runs over the whole table per recall, and
            # json.loads-ing both vectors for every row dominated it.
            api_vec = json.loads(r["api_vec"]) if (q_api is not None and r["api_vec"]) else None
            if q_api is not None and api_vec is not None:
                vec_sim = cosine_similarity(q_api, api_vec)
                has_api_vec = True
            else:
                vec_sim = cosine_similarity(q_local, json.loads(r["local_vec"]))
                has_api_vec = False

            c_words = set(re.findall(r"\w+", (content + " " + r["tags"]).lower()))
            overlap = (len(q_words & c_words) / len(q_words)) if q_words else 0.0
            if q and overlap == 0 and vec_sim < (0.65 if has_api_vec else 0.42):
                continue
            # Last touch: last_accessed_at when known, else the last save
            # (updated_at), else creation. Rows written before this column
            # existed carry NULL and fall back the same way.
            now_ms = int(time.time() * 1000)
            last_touch = r["last_accessed_at"] or r["updated_at"] or r["created_at"]
            eff_imp = _effective_importance(r["importance"], last_touch, now_ms)
            imp_boost = (eff_imp - 1) * 0.03
            recency = _recency_bonus(last_touch, now_ms)
            score = (vec_sim * 0.72) + (overlap * 0.28) + imp_boost + recency

            scored.append(
                (
                    score,
                    {
                        "id": r["id"],
                        "category": r["category"],
                        "content": content,
                        "tags": r["tags"],
                        "importance": r["importance"],
                        # Decayed ranking weight, for visibility: the stored
                        # importance never changes, this is what recall used.
                        "effectiveImportance": round(eff_imp, 2),
                        "score": round(score, 4),
                        "createdAt": r["created_at"],
                    },
                )
            )

        scored.sort(key=lambda x: x[0], reverse=True)
        top = [item for _, item in scored[: max(1, min(limit, 30))]]
        if top:
            # Recalling a memory is a touch: its decay clock restarts, so
            # facts the agent actually uses stay fresh. One UPDATE for the
            # returned rows only — scanned-but-skipped rows are untouched.
            # Never raises: a failed touch must not fail a recall.
            try:
                touch_ms = int(time.time() * 1000)
                with self._lock, self._connect() as conn:
                    conn.execute(
                        f"UPDATE memories SET last_accessed_at = ? WHERE id IN ({','.join('?' * len(top))})",
                        (touch_ms, *[item["id"] for item in top]),
                    )
            except Exception:
                pass
        return top

    def list_recent_memories(self, limit: int = 30) -> List[Dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT id, category, content, tags, importance, created_at FROM memories ORDER BY updated_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [dict(r) for r in rows]

    def delete_memory(self, mem_id: int) -> bool:
        with self._lock, self._connect() as conn:
            cur = conn.execute("DELETE FROM memories WHERE id = ?", (int(mem_id),))
            return cur.rowcount > 0

    def prune_memories(
        self,
        max_age_days: int = 180,
        keep_importance: int = 4,
        dry_run: bool = False,
    ) -> Dict[str, Any]:
        """Delete stale low-importance memories (decay/compression).

        A memory is stale when it has not been touched for ``max_age_days``
        — touched means recalled (``last_accessed_at``), re-saved
        (``updated_at``), or, for rows written before the touch clock
        existed, created (``created_at``). This is the same last-touch
        definition recall uses, so a fact the agent actually uses is never
        pruned just for being old: use it or lose it applies to deletion
        too. Importance is judged on the *effective* (decayed) value, not
        the stored peak — the same ``_effective_importance`` recall ranks
        by — so a fact whose ranking weight has decayed below
        ``keep_importance`` no longer earns its forever-keep, even if it
        was once importance 5. Prune and recall finally agree on what
        "important" means.
        ``dry_run=True`` reports what would be deleted without deleting.
        Returns {"deleted": n, "kept": m, "dryRun": bool}.
        """
        now_ms = int(time.time() * 1000)
        cutoff = now_ms - int(max_age_days) * 86400000
        # Last touch, same COALESCE as recall: rows written before the
        # column existed carry NULL and fall back to their last save.
        touch = "COALESCE(last_accessed_at, updated_at, created_at)"
        with self._lock, self._connect() as conn:
            stale = conn.execute(
                f"SELECT id, importance, {touch} AS touch "
                f"FROM memories WHERE {touch} < ?",
                (cutoff,),
            ).fetchall()
            total = conn.execute("SELECT COUNT(*) AS n FROM memories").fetchone()["n"]
            # Effective importance, not the stored peak: a stale fact is
            # kept only while its decayed weight is still at the bar.
            # Evaluated in Python on purpose — the exact same function
            # recall uses, so the two can never drift apart.
            to_delete = [
                r["id"] for r in stale
                if _effective_importance(r["importance"], r["touch"], now_ms)
                < int(keep_importance)
            ]
            if to_delete and not dry_run:
                conn.execute(
                    f"DELETE FROM memories WHERE id IN "
                    f"({','.join('?' * len(to_delete))})",
                    tuple(to_delete),
                )
            return {
                "deleted": len(to_delete) if not dry_run else 0,
                "wouldDelete": len(to_delete),
                "kept": int(total) - len(to_delete),
                "dryRun": bool(dry_run),
            }

    def merge_duplicate_memories(
        self,
        similarity: float = DEDUP_SIMILARITY,
        dry_run: bool = False,
    ) -> Dict[str, Any]:
        """Collapse duplicates already in the DB (e.g. saved before dedup).

        Groups by normalized text, then by local-vector similarity within a
        category. Keeps the highest-importance (then newest) copy, deletes
        the rest. Returns {"merged": n, "groups": g, "dryRun": bool}.
        """
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT id, category, content, importance, local_vec, created_at, updated_at "
                "FROM memories ORDER BY importance DESC, updated_at DESC"
            ).fetchall()
        seen_norm: Dict[Tuple[str, str], Dict[str, Any]] = {}
        seen_vec: List[Dict[str, Any]] = []
        to_delete: List[int] = []
        groups = 0
        for r in rows:
            key = (r["category"].lower(), _normalize_memory_text(r["content"]))
            if key in seen_norm:
                to_delete.append(int(r["id"]))
                groups += 1
                continue
            vec = None
            try:
                vec = json.loads(r["local_vec"])
            except Exception:
                vec = None
            dup_of = None
            if vec is not None:
                for kept in seen_vec:
                    if kept["category"].lower() == r["category"].lower() and cosine_similarity(vec, kept["vec"]) >= similarity:
                        dup_of = kept
                        break
            if dup_of is not None:
                to_delete.append(int(r["id"]))
                groups += 1
                continue
            seen_norm[key] = dict(r)
            if vec is not None:
                seen_vec.append({"category": r["category"], "vec": vec})
        if to_delete and not dry_run:
            with self._lock, self._connect() as conn:
                conn.execute(
                    f"DELETE FROM memories WHERE id IN ({','.join('?' * len(to_delete))})",
                    tuple(to_delete),
                )
        return {"merged": len(to_delete) if not dry_run else 0,
                "wouldMerge": len(to_delete), "groups": groups, "dryRun": bool(dry_run)}

    # ---- Core Profile ----
    def set_profile(self, key: str, value: str) -> Dict[str, Any]:
        now_ms = int(time.time() * 1000)
        k = key.strip().lower()
        v = value.strip()
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO user_profile (key, value, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
                """,
                (k, v, now_ms),
            )
        return {"ok": True, "key": k, "value": v}

    def get_profile(self) -> Dict[str, str]:
        with self._lock, self._connect() as conn:
            rows = conn.execute("SELECT key, value FROM user_profile ORDER BY key").fetchall()
        return {r["key"]: r["value"] for r in rows}

    # ---- Cron Jobs & Reminders ----
    def create_cron_job(
        self,
        title: str,
        instruction: str,
        schedule_type: str,
        schedule_value: str,
        auto_execute: bool = False,
        action_type: str = "agent",
        action_target: str = "",
        active_hours: Optional[str] = None,
        timezone: Optional[str] = None,
        stagger_ms: Any = None,
        max_runs: Any = None,
    ) -> Dict[str, Any]:
        now_ms = int(time.time() * 1000)
        norm_type = _normalize_schedule_type(schedule_type)
        # Per-job timezone (Run 82, OpenClaw cron tz): validated here,
        # before the row exists. The zone governs both the schedule's wall
        # clock and the active-hours window; None = PC local time.
        zone = normalize_timezone(timezone)
        # Schedule-level stagger window (Run 84, OpenClaw cron staggerMs):
        # validated here, before the row exists. None = no explicit
        # window (the default applies: 5 min for recurring top-of-hour
        # schedules, 0 otherwise); 0 = fire exactly on schedule. A
        # supplied-but-unusable value is refused, like a bad timezone.
        stagger: Optional[int] = None
        if stagger_ms is not None:
            stagger = normalize_stagger_ms(stagger_ms)
            if stagger is None:
                raise ValueError(
                    "staggerMs must be a non-negative integer number of "
                    "milliseconds (0 = exact, max 3600000)"
                )
        # Run budget (Run 105, OpenClaw cron maxRuns): validated here,
        # before the row exists. None = unlimited (the old behaviour);
        # a supplied-but-unusable value is refused, like a bad timezone.
        budget: Optional[int] = None
        if max_runs is not None:
            budget = normalize_max_runs(max_runs)
            if budget is None:
                raise ValueError(
                    "maxRuns must be an integer from 1 to 100 "
                    "(or omitted for unlimited)"
                )
        next_run = compute_next_run_ms(norm_type, schedule_value, now_ms, timezone=zone)
        # Active-hours window (Run 80, OpenClaw cron activeHours): validated
        # here, before the row exists, so a bad window or a schedule that
        # can never land inside it is refused instead of creating a job
        # that silently never fires. Stored normalized ("08:00-22:00").
        window = parse_active_hours(active_hours)
        if window is not None and not can_schedule_reach_active_hours(
            norm_type, schedule_value, window[0], window[1], now_ms, timezone=zone,
            stagger_ms=stagger,
        ):
            raise ValueError(
                f"Schedule {schedule_value!r} can never fire inside active hours "
                f"{format_active_hours(window[0], window[1])!r}"
            )
        stored_window = (
            format_active_hours(window[0], window[1]) if window is not None else None
        )
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO cron_jobs (title, instruction, schedule_type, schedule_value, next_run_at, enabled, auto_execute, action_type, action_target, active_hours, timezone, stagger_ms, max_runs, run_count, created_at)
                VALUES (?, ?, ?, ?, ?, 1, ?, ?, ?, ?, ?, ?, ?, 0, ?)
                """,
                (
                    title.strip(),
                    instruction.strip(),
                    norm_type,
                    schedule_value.strip(),
                    next_run,
                    1 if auto_execute else 0,
                    (action_type or "agent").strip(),
                    (action_target or "").strip(),
                    stored_window,
                    zone,
                    stagger,
                    budget,
                    now_ms,
                ),
            )
            jid = cur.lastrowid
            # The stagger offset needs the real job id, which only exists
            # after the INSERT — recompute the first run with it now, in
            # the same locked block, so no poll can fire the unstaggered
            # time in between. Only recurring top-of-hour schedules move;
            # everything else keeps the plain next run computed above.
            if norm_type in ("cron", "daily"):
                staggered = compute_next_run_ms(
                    norm_type, schedule_value, now_ms, timezone=zone,
                    job_id=jid, stagger_ms=stagger,
                )
                if staggered != next_run:
                    next_run = staggered
                    conn.execute(
                        "UPDATE cron_jobs SET next_run_at = ? WHERE id = ?",
                        (next_run, jid),
                    )
        # Run 86: the job now exists (committed above) — tell the hooks.
        # The payload carries the stored values (stripped), never the
        # instruction text. Every creation path goes through here
        # (dashboard POST /api/cron, the agent tool, the macro
        # scheduler), so one emit covers them all.
        self._emit_cron_event(
            CRON_JOB_CREATED,
            job_event_payload(
                {
                    "id": jid,
                    "title": title.strip(),
                    "schedule_type": norm_type,
                },
                scheduleValue=schedule_value.strip(),
            ),
        )
        return {
            "ok": True,
            "id": jid,
            "title": title,
            "nextRunAt": next_run,
            "nextRunFormatted": datetime.fromtimestamp(next_run / 1000.0).strftime("%Y-%m-%d %H:%M:%S"),
            "activeHours": stored_window,
            "timezone": zone,
            "staggerMs": stagger,
            "maxRuns": budget,
            "runCount": 0,
        }

    def list_cron_jobs(self, include_disabled: bool = True) -> List[Dict[str, Any]]:
        sql = """SELECT cron_jobs.*, (SELECT outcome FROM cron_runs WHERE job_id=cron_jobs.id
                 ORDER BY id DESC LIMIT 1) AS lastOutcome FROM cron_jobs"""
        if not include_disabled:
            sql += " WHERE enabled = 1"
        sql += " ORDER BY next_run_at ASC"
        with self._lock, self._connect() as conn:
            rows = conn.execute(sql).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["nextRunFormatted"] = datetime.fromtimestamp(r["next_run_at"] / 1000.0).strftime("%Y-%m-%d %H:%M:%S")
            out.append(d)
        return out

    def get_cron_job(self, job_id: int) -> Optional[Dict[str, Any]]:
        """Return one cron job row as a dict, or None when it does not exist.

        Run 89 (OpenClaw ``cron.run``): the scheduler's manual run needs
        the fresh row — enabled flag, schedule type, pending retry — not
        a list scan. Same row shape as :meth:`list_cron_jobs` (plus the
        ``nextRunFormatted`` convenience key).
        """
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM cron_jobs WHERE id = ?", (int(job_id),)
            ).fetchone()
        if row is None:
            return None
        d = dict(row)
        d["nextRunFormatted"] = datetime.fromtimestamp(
            row["next_run_at"] / 1000.0
        ).strftime("%Y-%m-%d %H:%M:%S")
        return d

    def mark_cron_job_fired(self, job_id: int, now_ms: Optional[int] = None,
                          next_run_at_ms: Optional[int] = None):
        """Record that a job fired now; consume a one-shot job (Run 89).

        Mirrors what :meth:`poll_due_jobs` does when it hands a job to
        the scheduler — ``last_run_at`` is stamped, and a ``once`` job
        is disabled so it can never fire a second time. A manual run
        calls this *before* firing (same crash-safety as the poll: if
        the trigger dies mid-flight, the one-shot is already spent; a
        transient failure re-enables it via :meth:`schedule_retry`,
        exactly like a polled failure). A recurring job keeps its
        ``next_run_at`` — a manual run is an extra occurrence, not the
        scheduled one.

        Returns ``True`` when the run was spent, ``False`` when the job
        does not exist, and ``"exhausted"`` when the job exists but its
        budget is already spent. Callers must check for ``"exhausted"``
        explicitly (``is False`` does not catch it): a spent job must
        never fire a (max+1)-th time, whatever path asked for the run.

        Run 105 (OpenClaw cron maxRuns): a manual run spends one run of
        the budget too, in the same atomic write — when that was the
        last run the job retires here (disabled, like a spent one-shot),
        so the next manual attempt is honestly refused as ``disabled``
        instead of firing a (max+1)-th time.

        Run 106: the scheduler's poll path spends here too — a
        scheduled fire spends its run at fire time, not at poll-claim
        time, so an occurrence the active-hours gate skipped never
        spends a run (Run 105 limitation (80)). ``next_run_at_ms`` is
        for that path only: the poll already advanced the next run
        before the gate ran, so when the spend retires the job the
        stored next run is set back to the passed (pre-advance) value
        instead of leaving a future next run on a dead job — the
        dashboard card always shows the next run, so a retired job
        must show its last scheduled time, not a tomorrow that will
        never come (Run 105's display invariant). A manual run passes
        nothing and its ``next_run_at`` is untouched.

        Run 107 (OpenClaw launch gate, ``getPluginCommandRunBudgetError``
        in ``src/cron/plugin-command-schedule.ts`` — a launch is refused
        with ``"cron: plugin command schedule maxRuns exhausted"`` once
        ``count >= maxRuns``, and the final launch retires the job in
        the same transaction, so it "cannot be scheduled or forced
        again"): the spend itself refuses when the budget is already
        spent — the guard is part of the UPDATE's WHERE clause, so no
        interleaving fire can slip a (max+1)-th run past it. This
        closes the two windows Run 105/106 left open: a manual run
        fired while a spent job's final retry was still pending (the
        retry had re-enabled it), and a scheduled fire whose stale
        poll claim landed after a manual run spent the last run.
        """
        now = now_ms if now_ms is not None else int(time.time() * 1000)
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                """UPDATE cron_jobs
                   SET last_run_at = ?,
                       run_count = run_count + 1,
                       enabled = CASE
                           WHEN schedule_type = 'once' THEN 0
                           WHEN max_runs IS NOT NULL
                                AND run_count + 1 >= max_runs THEN 0
                           ELSE enabled END,
                       next_run_at = CASE
                           WHEN ? IS NOT NULL
                                AND schedule_type <> 'once'
                                AND max_runs IS NOT NULL
                                AND run_count + 1 >= max_runs THEN ?
                           ELSE next_run_at END
                   WHERE id = ?
                     AND NOT (max_runs IS NOT NULL
                              AND run_count >= max_runs)""",
                (now, next_run_at_ms, next_run_at_ms, int(job_id)),
            )
            if cur.rowcount > 0:
                return True
            # No row was spent: the job is gone, or it exists but its
            # budget is already spent (the guard above refused it).
            # The distinction matters to the caller — a missing job is
            # "not_found", a spent one is "budget-exhausted" — so read
            # it back; the UPDATE was the atomic decision, this SELECT
            # only classifies the refusal.
            row = conn.execute(
                "SELECT max_runs, run_count FROM cron_jobs WHERE id = ?",
                (int(job_id),),
            ).fetchone()
            if row is None:
                return False
            if is_exhausted(row["run_count"], row["max_runs"]):
                return "exhausted"
            return False

    def stamp_cron_job_last_run(self, job_id: int,
                                now_ms: Optional[int] = None) -> bool:
        """Stamp ``last_run_at`` for a fire that spends no run (Run 114).

        A retry is the same occurrence's re-attempt, so it spends
        nothing — but it IS a real run, and ``last_run_at`` means the
        last time the job actually ran. The poll claim used to stamp
        it for every claimed job (including ones the active-hours
        gate then skipped, so a deferred one-shot looked "run" —
        Run 105 limitation (91)); the claim never stamps any more,
        and a fresh fire stamps through :meth:`mark_cron_job_fired`.
        A retry fire stamps here instead, at the same point in
        ``_fire_job`` where a fresh fire spends — before the trigger
        runs, so a trigger that then fails still counts as a run,
        exactly like a fresh fire. Returns True when a row was
        stamped; False when the job is gone.
        """
        now = now_ms if now_ms is not None else int(time.time() * 1000)
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                "UPDATE cron_jobs SET last_run_at = ? WHERE id = ?",
                (now, int(job_id)),
            )
            return cur.rowcount > 0

    def restore_cron_job_claim(self, job_id: int,
                               next_run_at_ms: Optional[int] = None,
                               expected_next_run_at_ms: Optional[int] = None) -> bool:
        """Undo a poll claim whose fire never happened (Run 109).

        OpenClaw never needs this: its claim, budget check and
        charge share one transaction (``src/cron/store/run-queue.
        worker.ts`` — "The guard, receipt activation, and monotonic
        charge share this transaction"), so a failed charge leaves
        no claimed-but-unspent occurrence behind. Elora splits the
        claim (``poll_due_jobs`` advances ``next_run_at`` / disables
        a one-shot) from the spend (``_fire_job``), so when the
        spend itself fails — the store raised, the fire was refused
        with ``budget-spend-failed`` (Run 106, limitation (84)) —
        the occurrence is stranded: the next run already moved on,
        the budget is intact, and the occurrence never fires. This
        puts the claim back, so the next poll re-claims the same
        occurrence and fires it once the store works again:

        - recurring job: ``next_run_at`` goes back to the passed
          (pre-advance) value — but only when the stored value is
          still later than it, i.e. the restore only ever moves the
          next run backwards, never forwards over a row that is
          already due (or was hand-edited to an earlier time);
        - one-shot job: the claim disabled it, so it is re-enabled
          (its ``next_run_at`` was never advanced); a one-shot
          that is already enabled was never claimed-disabled, so
          nothing is undone for it.

        ``last_run_at`` is untouched by a restore — the claim never
        stamps it (Run 114), so there is no false stamp to undo; it
        stays at the job's last real fire. Returns True when a row was
        actually put back; False when the job is missing, already
        due/enabled, or ``next_run_at_ms`` was not given.

        Run 111 (Run 109 limitation (86)): ``expected_next_run_at_ms``
        is the value the claim advanced the job to — the poll records
        it in the dict as ``claimed_next_run_at``. When it is given,
        the restore is a compare-and-swap: a recurring job is only
        put back when the stored next run still equals it. If the
        owner edited the job to a different (later) next run in the
        milliseconds between the claim and the failed spend, the
        stored value no longer matches, the restore refuses, and the
        edit stands — the occurrence it superseded stays lost instead
        of firing at a time the owner moved away from. Without the
        expected value the old behaviour stands, so old callers keep
        working. The one-shot branch never consults it: the claim's
        only write there was the disable, and re-enabling never
        touches ``next_run_at``, so a time edit on a one-shot is
        never clobbered either way.
        """
        if next_run_at_ms is None:
            return False
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT schedule_type, next_run_at, enabled "
                "FROM cron_jobs WHERE id = ?",
                (int(job_id),),
            ).fetchone()
            if row is None:
                return False
            if row["schedule_type"] == "once":
                if row["enabled"]:
                    return False
                conn.execute(
                    "UPDATE cron_jobs SET enabled = 1 WHERE id = ?",
                    (int(job_id),),
                )
                return True
            if row["next_run_at"] <= next_run_at_ms:
                return False
            if (
                isinstance(expected_next_run_at_ms, int)
                and row["next_run_at"] != expected_next_run_at_ms
            ):
                return False
            conn.execute(
                "UPDATE cron_jobs SET next_run_at = ? WHERE id = ?",
                (int(next_run_at_ms), int(job_id)),
            )
            return True

    def defer_cron_job(self, job_id: int, next_run_at_ms: int) -> bool:
        """Move a claimed one-shot to a later run time and re-enable it
        (Run 110).

        OpenClaw defers a one-shot ("at") job whose run is rejected
        outside its active hours instead of dropping it
        (``src/cron/service/timer-execution.ts`` — a rejected "at"
        run returns ``admissionDeferred: true`` with reason
        ``"active-hours"``, and ``src/cron/service/jobs-scheduling.
        ts`` ``earlierUserWindowRetry`` wakes the timer at the first
        active minute, ``firstCronActiveTimeInRange``). Elora's
        one-shot used to be consumed by the poll claim itself
        (disabled in ``poll_due_jobs``), so an active-hours skip
        recorded the loss and the job never fired (Run 80
        limitation (81)). This is the store half of the fix: the
        scheduler computes the next window opening and this method
        puts the job there — enabled again, with its budget untouched
        (a skip never spends a run, Run 106), so the next poll
        re-claims it at the deferred time and fires it.

        Only one-shot jobs defer (recurring jobs already wait for
        their next occurrence), and the move is forward-only: a row
        whose stored ``next_run_at`` is already at or past the
        passed time — a hand-edit, or a second deferral — is never
        pulled back to an earlier time (the Run 109 limitation (86)
        discipline, applied to this new write too). Returns True
        when a row was actually moved; False when the job is
        missing, not a one-shot, or already at/past the target
        time. ``last_run_at`` is untouched by a deferral — the claim
        never stamps it (Run 114), so a deferred job keeps the stamp
        of its last real fire (or none) until it actually fires.
        """
        if not isinstance(next_run_at_ms, int):
            return False
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT schedule_type, next_run_at "
                "FROM cron_jobs WHERE id = ?",
                (int(job_id),),
            ).fetchone()
            if row is None:
                return False
            if row["schedule_type"] != "once":
                return False
            if (
                row["next_run_at"] is not None
                and row["next_run_at"] >= next_run_at_ms
            ):
                return False
            conn.execute(
                "UPDATE cron_jobs SET next_run_at = ?, enabled = 1 "
                "WHERE id = ?",
                (int(next_run_at_ms), int(job_id)),
            )
            return True

    def retire_cron_job_if_exhausted(self, job_id: int,
                                     now_ms: Optional[int] = None) -> bool:
        """Retire a job whose run budget is spent, right now (Run 107).

        The same shape as the poll's defensive retire in
        :meth:`poll_due_jobs` — disabled, retry state cleared — but
        callable on demand instead of waiting for the next poll. The
        scheduler calls it the moment a retry settles:
        a retry spends nothing (it is the same occurrence's re-attempt),
        so a job whose final occurrence failed transiently and then
        succeeded on retry would otherwise sit enabled with
        ``run_count == max_runs`` until the next poll retired it — and
        in that window a manual run could spend a (max+1)-th run (Run
        105 limitation (83)). Run 108 applies the same settle-point
        retire to a final failure (limitation (85)): a job whose final
        retry failed must not sit enabled until the next poll either.
        OpenClaw never has that state: its
        ``retirePluginCommandJob`` runs in the same transaction as the
        launch charge, so a spent job is retired before any later fire
        can see it enabled. Returns True when a row was retired;
        False when the job is missing, unlimited, or still has budget
        left. ``next_run_at`` is left exactly as the defensive retire
        leaves it — the occurrence time is not recoverable here, and
        the card's "Completed · N/N runs" line is the display for a
        spent job. ``last_run_at`` is untouched here: only a fire
        stamps it (Run 114), so a retire never claims the job ran now.
        """
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                """UPDATE cron_jobs
                   SET enabled = 0,
                       retry_count = 0, retry_at = NULL
                   WHERE id = ?
                     AND enabled = 1
                     AND max_runs IS NOT NULL
                     AND run_count >= max_runs""",
                (int(job_id),),
            )
            return cur.rowcount > 0

    def _update_cron_job_enabled(self, job_id: int, enabled: bool) -> Optional[Dict[str, Any]]:
        """Set a job's enabled flag; return its identity row, or None if missing.

        Internal, event-free path (Run 86): the scheduler's
        disable-on-final-failure is bookkeeping, not an owner mutation,
        and the ``cron:job:failed`` event already describes it — so the
        scheduler calls this instead of :meth:`toggle_cron_job`.
        ``schedule_retry`` and ``poll_due_jobs`` change the flag with
        their own SQL for the same reason and never come through here.
        """
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT id, title, schedule_type, schedule_value "
                "FROM cron_jobs WHERE id = ?",
                (int(job_id),),
            ).fetchone()
            if row is None:
                return None
            conn.execute(
                "UPDATE cron_jobs SET enabled = ? WHERE id = ?",
                (1 if enabled else 0, int(job_id)),
            )
            return dict(row)

    def toggle_cron_job(self, job_id: int, enabled: bool) -> bool:
        # Run 86: the owner-facing mutation — enable / disable from the
        # dashboard toggle or the agent tool. Fires cron:job:updated
        # (with the new flag) after the write commits; a missing job
        # returns False and fires nothing.
        row = self._update_cron_job_enabled(job_id, enabled)
        if row is None:
            return False
        self._emit_cron_event(
            CRON_JOB_UPDATED,
            job_event_payload(row, enabled=bool(enabled)),
        )
        return True

    def update_cron_job(self, job_id: int, **fields: Any) -> Optional[Dict[str, Any]]:
        """Partially update a cron job (Run 88, OpenClaw ``cron.update`` /
        ``applyJobPatch`` in the local clone
        ``~/workspace/agent-refs/openclaw``, MIT-licensed).

        OpenClaw's update is a patch: ``cron.update(job.id, patch)``
        changes only the fields the patch names (its tests patch
        ``{ name: "Renamed" }``, ``{ enabled: ... }``,
        ``{ delivery: { target: "owner" } }``, ``{ payload }``), and
        the mutation goes through the mutation-completion guard
        (``src/cron/mutation-completion.ts``: ``cron.add`` /
        ``cron.update`` / ``cron.remove``) so one invocation keeps
        only the effect its mutation owner accepted. Elora's own
        patch, same idea, Elora's shape — no wholesale copy, the
        validation and the reschedule rules below are Elora's:

        - Only the fields passed change; anything else keeps its
          stored value. ``None`` clears ``active_hours`` /
          ``timezone`` / ``stagger_ms`` (back to "no window" / PC
          local time / the default stagger window) and ``max_runs``
          (back to unlimited). Any other keyword raises ``TypeError``
          — a patch with a misspelled field is refused rather than
          silently ignored.
        - Validation is creation's validation (Run 80/82/84) run on
          the *merged* values, before anything is written: the
          schedule must still parse, the timezone must still resolve,
          the stagger window must still be usable, and a job with an
          active-hours window must still be able to reach it — a bad
          patch raises ``ValueError`` and the row is untouched.
        - When a schedule-affecting field changes (``schedule_type``,
          ``schedule_value``, ``timezone``, ``stagger_ms``),
          ``next_run_at`` is recomputed from now with the job id and
          the stagger (exactly like creation's post-INSERT recompute),
          and any pending retry is cleared — the old failure belonged
          to the old schedule. Editing only the title / instruction /
          action leaves ``next_run_at`` alone.
        - A spent one-shot (disabled, ``next_run_at`` in the past)
          rescheduled to a future time is re-enabled — unless the
          patch itself sets ``enabled``, which always wins. A paused
          recurring job keeps its pause — only the spent-once case
          resurrects.
        - Run budget (Run 105, OpenClaw cron maxRuns 1–100): lowering
          ``max_runs`` onto the count already run retires the job at
          update time (disabled), unless the patch explicitly sets
          ``enabled`` — explicit wins, and the poll retires it before
          any fresh occurrence can fire. A retry pending for the final
          occurrence is the one exception: the occurrence was already
          counted, and disabling the job would swallow its re-attempt
          — the poll retires the job after the retry fires. Raising
          the budget above the count (or clearing it) on a job that
          retired on its budget resumes it, unless the patch
          explicitly sets ``enabled``; a spent one-shot is not resumed
          by a budget change alone — it still needs a reschedule to a
          future time.
        - A patch that changes nothing effective returns the current
          job with ``changed == []`` and fires no event. A missing job
          returns ``None`` and fires nothing.
        - After the write commits, ``cron:job:updated`` fires (the
          Run 86 event — until now it only ever fired for a toggle)
          with ``changed`` (the API-style field names that changed)
          plus the new schedule shape (``scheduleValue`` /
          ``activeHours`` / ``timezone`` / ``staggerMs`` /
          ``enabled``, when changed). The instruction text is never
          in the payload — only ``"instruction"`` in ``changed``.
        - Read, validate and write happen in one locked block, so a
          concurrent toggle can never be silently overwritten by a
          stale read (the validation is pure computation, no I/O —
          the scheduler's poll holds the same lock across the same
          schedule math).
        """
        allowed = {
            "title", "instruction", "schedule_type", "schedule_value",
            "auto_execute", "action_type", "action_target",
            "active_hours", "timezone", "stagger_ms", "enabled",
            "max_runs",
        }
        unknown = sorted(set(fields) - allowed)
        if unknown:
            raise TypeError(
                f"Unknown cron job field(s): {', '.join(unknown)}"
            )
        if not fields:
            raise ValueError("Nothing to update: pass at least one field")

        now_ms = int(time.time() * 1000)
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM cron_jobs WHERE id = ?", (int(job_id),)
            ).fetchone()
            if row is None:
                return None
            cur = dict(row)

            def _pick(name, current):
                return fields[name] if name in fields else current

            # --- validate the merged values (same guards as creation) ---
            title = _pick("title", cur["title"])
            if not isinstance(title, str) or not title.strip():
                raise ValueError("title must be a non-empty string")
            title = title.strip()
            instruction = _pick("instruction", cur["instruction"])
            if not isinstance(instruction, str) or not instruction.strip():
                raise ValueError("instruction must be a non-empty string")
            instruction = instruction.strip()
            raw_stype = _pick("schedule_type", cur["schedule_type"])
            if not isinstance(raw_stype, str):
                raise ValueError("schedule_type must be a string")
            stype = _normalize_schedule_type(raw_stype)
            sval = _pick("schedule_value", cur["schedule_value"])
            if not isinstance(sval, str) or not sval.strip():
                raise ValueError("schedule_value must be a non-empty string")
            sval = sval.strip()
            auto_execute = _pick("auto_execute", bool(cur["auto_execute"]))
            if not isinstance(auto_execute, bool):
                raise ValueError("auto_execute must be a boolean")
            action_type = _pick("action_type", cur["action_type"])
            if not isinstance(action_type, str):
                raise ValueError("action_type must be a string")
            action_type = action_type.strip() or "agent"
            action_target = _pick("action_target", cur["action_target"])
            if not isinstance(action_target, str):
                raise ValueError("action_target must be a string")
            action_target = action_target.strip()
            enabled = _pick("enabled", bool(cur["enabled"]))
            if not isinstance(enabled, bool):
                raise ValueError("enabled must be a boolean")
            raw_window = _pick("active_hours", cur["active_hours"])
            if raw_window is not None and not isinstance(raw_window, str):
                raise ValueError("active_hours must be a string or null")
            window = parse_active_hours(raw_window)
            zone = normalize_timezone(_pick("timezone", cur["timezone"]))
            raw_stagger = _pick("stagger_ms", cur["stagger_ms"])
            stagger: Optional[int] = None
            if raw_stagger is not None:
                stagger = normalize_stagger_ms(raw_stagger)
                if stagger is None:
                    raise ValueError(
                        "staggerMs must be a non-negative integer number of "
                        "milliseconds (0 = exact, max 3600000)"
                    )
            # Run budget (Run 105, OpenClaw cron maxRuns 1–100): the
            # merged value is validated like creation's; None clears
            # back to unlimited.
            raw_budget = _pick("max_runs", cur["max_runs"])
            budget: Optional[int] = None
            if raw_budget is not None:
                budget = normalize_max_runs(raw_budget)
                if budget is None:
                    raise ValueError(
                        "maxRuns must be an integer from 1 to 100 "
                        "(or null for unlimited)"
                    )
            # The merged schedule must still parse, and (like creation) a
            # job with an active-hours window must still be able to reach
            # it — otherwise the patch would build a job that never fires.
            compute_next_run_ms(stype, sval, now_ms, timezone=zone)
            if window is not None and not can_schedule_reach_active_hours(
                stype, sval, window[0], window[1], now_ms, timezone=zone,
                stagger_ms=stagger,
            ):
                raise ValueError(
                    f"Schedule {sval!r} can never fire inside active hours "
                    f"{format_active_hours(window[0], window[1])!r}"
                )
            stored_window = (
                format_active_hours(window[0], window[1])
                if window is not None else None
            )

            # --- what actually changes (API-style names, for the event) ---
            new_values = {
                "title": title,
                "instruction": instruction,
                "schedule_type": stype,
                "schedule_value": sval,
                "auto_execute": 1 if auto_execute else 0,
                "action_type": action_type,
                "action_target": action_target,
                "active_hours": stored_window,
                "timezone": zone,
                "stagger_ms": stagger,
                "max_runs": budget,
                "enabled": 1 if enabled else 0,
            }
            api_names = {
                "title": "title",
                "instruction": "instruction",
                "schedule_type": "scheduleType",
                "schedule_value": "scheduleValue",
                "auto_execute": "autoExecute",
                "action_type": "actionType",
                "action_target": "actionTarget",
                "active_hours": "activeHours",
                "timezone": "timezone",
                "stagger_ms": "staggerMs",
                "max_runs": "maxRuns",
                "enabled": "enabled",
            }
            changed = [
                api_names[col]
                for col in (
                    "title", "instruction", "schedule_type", "schedule_value",
                    "auto_execute", "action_type", "action_target",
                    "active_hours", "timezone", "stagger_ms", "max_runs",
                    "enabled",
                )
                if new_values[col] != cur[col]
            ]
            schedule_changed = any(
                c in changed
                for c in ("scheduleType", "scheduleValue", "timezone", "staggerMs")
            )
            next_run = cur["next_run_at"]
            if schedule_changed:
                # Recompute with the job id, like creation's post-INSERT
                # recompute — a recurring top-of-hour job keeps its
                # deterministic stagger offset under the new schedule.
                next_run = compute_next_run_ms(
                    stype, sval, now_ms, timezone=zone,
                    job_id=int(job_id), stagger_ms=stagger,
                )
                if next_run != cur["next_run_at"]:
                    changed.append("nextRunAt")
            resurrect = (
                schedule_changed
                and "enabled" not in fields
                and cur["schedule_type"] == "once"
                and not cur["enabled"]
                and cur["next_run_at"] <= now_ms
                and next_run > now_ms
            )
            if resurrect:
                # A spent one-shot rescheduled to the future must be able
                # to fire again; a paused recurring job is untouched.
                new_values["enabled"] = 1
                enabled = True
                if "enabled" not in changed:
                    changed.append("enabled")

            # Run budget (Run 105, OpenClaw cron maxRuns): the merged
            # budget decides whether the job may still fire. Lowering
            # it onto the count already run retires the job now —
            # unless the patch explicitly sets enabled (explicit wins,
            # and the poll retires it before any fresh occurrence can
            # fire). Raising it above the count — or clearing it — on
            # a job that retired on its budget resumes it, but only
            # when it still has a future occurrence: a spent one-shot
            # is not resurrected by a budget change alone (that needs
            # the reschedule rule above, which just ran).
            was_exhausted = (
                cur["max_runs"] is not None
                and cur["run_count"] >= cur["max_runs"]
            )
            now_exhausted = (
                budget is not None and cur["run_count"] >= budget
            )
            has_future_run = not (stype == "once" and next_run <= now_ms)
            # A retry pending for the final occurrence is the one
            # exception to retiring here: the occurrence was already
            # counted, and the retry is its re-attempt — disabling the
            # job now would swallow it. The retry's success retires
            # the job at once (Run 107); a final failure leaves it
            # for the next poll's defensive retire, and the spend
            # refuses any fire in between, so no (max+1)-th run can
            # slip through either way.
            retry_pending = cur["retry_at"] is not None
            if (
                now_exhausted
                and "enabled" not in fields
                and not retry_pending
            ):
                new_values["enabled"] = 0
                enabled = False
            elif (
                was_exhausted
                and not now_exhausted
                and has_future_run
                and "enabled" not in fields
            ):
                new_values["enabled"] = 1
                enabled = True
            if (
                new_values["enabled"] != cur["enabled"]
                and "enabled" not in changed
            ):
                changed.append("enabled")

            if not changed:
                # Nothing effective changed — return the current job, no
                # write, no event. (A no-op patch is not an update.)
                return {
                    "ok": True,
                    "id": cur["id"],
                    "title": cur["title"],
                    "nextRunAt": cur["next_run_at"],
                    "nextRunFormatted": datetime.fromtimestamp(
                        cur["next_run_at"] / 1000.0
                    ).strftime("%Y-%m-%d %H:%M:%S"),
                    "activeHours": cur["active_hours"],
                    "timezone": cur["timezone"],
                    "staggerMs": cur["stagger_ms"],
                    "maxRuns": cur["max_runs"],
                    "runCount": cur["run_count"],
                    "changed": [],
                }

            sets = ", ".join(f"{col} = ?" for col in new_values)
            params = list(new_values.values())
            if schedule_changed:
                # The old retry belonged to the old schedule: a fresh
                # schedule starts from a clean retry count.
                sets += ", next_run_at = ?, retry_count = 0, retry_at = NULL"
                params.append(next_run)
            params.append(int(job_id))
            conn.execute(
                f"UPDATE cron_jobs SET {sets} WHERE id = ?", params
            )
            updated = dict(
                conn.execute(
                    "SELECT * FROM cron_jobs WHERE id = ?", (int(job_id),)
                ).fetchone()
            )
        # The job now carries the new values (committed above) — tell
        # the hooks. The payload carries the new schedule shape, never
        # the instruction text (only "instruction" in ``changed``).
        extra: Dict[str, Any] = {"changed": sorted(changed)}
        if "scheduleValue" in changed:
            extra["scheduleValue"] = sval
        if "activeHours" in changed:
            extra["activeHours"] = stored_window
        if "timezone" in changed:
            extra["timezone"] = zone
        if "staggerMs" in changed:
            extra["staggerMs"] = stagger
        if "maxRuns" in changed:
            extra["maxRuns"] = budget
        if "enabled" in changed:
            extra["enabled"] = bool(enabled)
        self._emit_cron_event(
            CRON_JOB_UPDATED,
            job_event_payload(updated, **extra),
        )
        return {
            "ok": True,
            "id": updated["id"],
            "title": updated["title"],
            "nextRunAt": updated["next_run_at"],
            "nextRunFormatted": datetime.fromtimestamp(
                updated["next_run_at"] / 1000.0
            ).strftime("%Y-%m-%d %H:%M:%S"),
            "activeHours": updated["active_hours"],
            "timezone": updated["timezone"],
            "staggerMs": updated["stagger_ms"],
            "maxRuns": updated["max_runs"],
            "runCount": updated["run_count"],
            "changed": sorted(changed),
        }

    def record_cron_run(self, job_id: int, outcome: str) -> None:
        with self._lock, self._connect() as conn:
            conn.execute("INSERT INTO cron_runs(job_id, started_at, outcome) VALUES (?, ?, ?)",
                         (job_id, int(time.time() * 1000), outcome))
            conn.execute("""DELETE FROM cron_runs WHERE job_id=? AND id NOT IN
                         (SELECT id FROM cron_runs WHERE job_id=? ORDER BY id DESC LIMIT 50)""",
                         (job_id, job_id))

    # -- durable manual-run records (Run 92, OpenClaw
    # commitCronRunRequests / cron.requestRuns) -----------------------
    # Run 91 kept queued manual runs in memory only: a restart dropped
    # every queued/running/finished record, so the dashboard's GET
    # /api/cron/runs/<id> answered 404 ("run no longer tracked") and a
    # run that was queued across the restart fired never, leaving no
    # trace at all. These rows are the durable commit OpenClaw makes
    # before its run-queue adopts a request: the scheduler writes the
    # record at enqueue, updates it at every status change, and on
    # boot marks whatever is still unfinished as interrupted — the
    # owner always sees what happened to the run they asked for.
    # Statuses: 'queued' | 'running' | 'done' | 'interrupted'. The
    # result is the run_job_now-shaped dict (ok/ran/reason/jobId),
    # JSON-encoded; it never carries the instruction text.

    def save_manual_run(
        self, run_id: str, job_id: int, created_at_ms: Optional[int] = None
    ) -> None:
        """Durably admit one queued manual run (status 'queued')."""
        now = created_at_ms if created_at_ms is not None else int(time.time() * 1000)
        with self._lock, self._connect() as conn:
            conn.execute(
                "INSERT INTO cron_manual_runs(run_id, job_id, status, result_json,"
                " created_at, finished_at) VALUES (?, ?, 'queued', NULL, ?, NULL)",
                (str(run_id), int(job_id), now),
            )

    def update_manual_run(
        self,
        run_id: str,
        status: str,
        result: Optional[Dict[str, Any]] = None,
        finished_at_ms: Optional[int] = None,
    ) -> bool:
        """Move one durable run record to ``status``; True when it existed.

        ``result`` is stored JSON-encoded (or NULL to leave it unset);
        ``finished_at_ms`` defaults to now for 'done'/'interrupted'
        and stays NULL for 'queued'/'running' unless given.
        """
        if status in ("done", "interrupted") and finished_at_ms is None:
            finished_at_ms = int(time.time() * 1000)
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                "UPDATE cron_manual_runs SET status = ?, result_json = ?,"
                " finished_at = ? WHERE run_id = ?",
                (
                    status,
                    json.dumps(result) if result is not None else None,
                    finished_at_ms,
                    str(run_id),
                ),
            )
            return cur.rowcount > 0

    @staticmethod
    def _manual_run_record(row: sqlite3.Row) -> Dict[str, Any]:
        """One cron_manual_runs row in the API record shape."""
        result = None
        if row["result_json"]:
            try:
                result = json.loads(row["result_json"])
            except (TypeError, ValueError):
                result = None
        return {
            "runId": row["run_id"],
            "jobId": row["job_id"],
            "status": row["status"],
            "result": result,
            "createdAtMs": row["created_at"],
            "finishedAtMs": row["finished_at"],
        }

    def get_manual_run(self, run_id: str) -> Optional[Dict[str, Any]]:
        """One durable manual-run record, or None when unknown."""
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM cron_manual_runs WHERE run_id = ?", (str(run_id),)
            ).fetchone()
        return self._manual_run_record(row) if row is not None else None

    def list_manual_runs(self, limit: int = 50) -> List[Dict[str, Any]]:
        """Durable manual-run records, newest first (cap = ``limit``)."""
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM cron_manual_runs"
                " ORDER BY created_at DESC, run_id DESC LIMIT ?",
                (int(limit),),
            ).fetchall()
        return [self._manual_run_record(r) for r in rows]

    def list_unfinished_manual_runs(self) -> List[Dict[str, Any]]:
        """Durable runs that never settled ('queued' / 'running')."""
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM cron_manual_runs WHERE status IN ('queued', 'running')"
                " ORDER BY created_at ASC, run_id ASC"
            ).fetchall()
        return [self._manual_run_record(r) for r in rows]

    def mark_interrupted_manual_runs(
        self,
        now_ms: Optional[int] = None,
        exclude_run_ids: Optional[Any] = None,
    ) -> int:
        """Mark every unfinished durable run 'interrupted'; returns the count.

        This is the boot-recovery step: a run that was queued or
        running when the process died never fired and never will — it
        is recorded honestly as interrupted (``reason: "interrupted"``)
        instead of vanishing. ``exclude_run_ids`` are runs live in the
        current process (a recovery called while the worker is
        running) — those keep their in-memory record and settle
        normally; they are never marked interrupted from under the
        worker.
        """
        now = now_ms if now_ms is not None else int(time.time() * 1000)
        exclude = {str(r) for r in (exclude_run_ids or [])}
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT run_id, job_id FROM cron_manual_runs"
                " WHERE status IN ('queued', 'running')"
            ).fetchall()
            count = 0
            for row in rows:
                if row["run_id"] in exclude:
                    continue
                result = {
                    "ok": False,
                    "ran": False,
                    "reason": "interrupted",
                    "jobId": row["job_id"],
                }
                conn.execute(
                    "UPDATE cron_manual_runs SET status = 'interrupted',"
                    " result_json = ?, finished_at = ? WHERE run_id = ?",
                    (json.dumps(result), now, row["run_id"]),
                )
                count += 1
            return count

    def prune_manual_runs(self, keep: int = 50) -> int:
        """Drop finished durable run records past the newest ``keep``.

        Only 'done' / 'interrupted' rows are ever pruned — a queued
        or running row is a run that has not fired yet, and losing it
        would silently drop the owner's request (same rule as the
        scheduler's in-memory cap, Run 91). Returns rows deleted.
        """
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                "DELETE FROM cron_manual_runs WHERE status IN ('done', 'interrupted')"
                " AND run_id NOT IN (SELECT run_id FROM cron_manual_runs"
                " WHERE status IN ('done', 'interrupted')"
                " ORDER BY created_at DESC, run_id DESC LIMIT ?)",
                (int(keep),),
            )
            return cur.rowcount

    def schedule_retry(self, job_id: int, delay_ms: int, now_ms: Optional[int] = None) -> Optional[int]:
        """Queue a retry for a failed occurrence (Run 81).

        Bumps ``retry_count`` and sets ``retry_at`` to ``now + delay`` so
        :meth:`poll_due_jobs` returns the job again when the retry is due.
        A one-shot job was disabled by the poll that fired it, so it is
        re-enabled here — otherwise its retry could never be polled; a
        recurring job is already enabled, so its flag is untouched. Returns
        the new retry count, or ``None`` when the job no longer exists
        (deleted between poll and failure).

        Run 105 (OpenClaw cron maxRuns): the same re-enable applies to
        a job whose budget was spent by the fire that failed it — the
        spend retired it, so without this the retry of its final
        occurrence could never be polled and would be silently lost.
        A job the owner paused mid-trigger is NOT re-enabled: its
        count is still below its budget, so the ``ELSE enabled`` arm
        keeps the pause, and the retry stays swallowed by the pause
        (the same as before this run).
        """
        now = now_ms if now_ms is not None else int(time.time() * 1000)
        try:
            delay = int(delay_ms)
        except (TypeError, ValueError):
            delay = 0
        if delay < 0:
            delay = 0
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                """UPDATE cron_jobs
                   SET retry_count = retry_count + 1,
                       retry_at = ?,
                       enabled = CASE WHEN schedule_type = 'once' THEN 1
                                      WHEN max_runs IS NOT NULL
                                           AND run_count >= max_runs THEN 1
                                      ELSE enabled END
                   WHERE id = ?""",
                (now + delay, int(job_id)),
            )
            if cur.rowcount == 0:
                return None
            row = conn.execute(
                "SELECT retry_count FROM cron_jobs WHERE id = ?", (int(job_id),)
            ).fetchone()
            return int(row[0]) if row else None

    def clear_retry(self, job_id: int) -> None:
        """Reset a job's retry state (Run 81).

        Called when an occurrence finally succeeds (or when a pending retry
        is swallowed by policy, e.g. an active-hours skip): the next failure
        starts from a clean count instead of inheriting a stale one.
        """
        with self._lock, self._connect() as conn:
            conn.execute(
                "UPDATE cron_jobs SET retry_count = 0, retry_at = NULL WHERE id = ?",
                (int(job_id),),
            )

    def delete_cron_job(self, job_id: int) -> bool:
        # Run 86: the owner-facing mutation — fires cron:job:deleted
        # after the row (and its runs) are gone. The identity row is
        # read before the DELETE so the event still knows the title and
        # the schedule shape; a missing job returns False and fires
        # nothing.
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT id, title, schedule_type, schedule_value "
                "FROM cron_jobs WHERE id = ?",
                (int(job_id),),
            ).fetchone()
            if row is None:
                return False
            conn.execute("DELETE FROM cron_runs WHERE job_id=?", (job_id,))
            conn.execute("DELETE FROM cron_jobs WHERE id = ?", (int(job_id),))
            job = dict(row)
        self._emit_cron_event(CRON_JOB_DELETED, job_event_payload(job))
        return True

    def poll_due_jobs(self, now_ms: Optional[int] = None) -> List[Dict[str, Any]]:
        now = now_ms or int(time.time() * 1000)
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """SELECT * FROM cron_jobs
                   WHERE enabled = 1
                     AND ((next_run_at <= ? AND (retry_at IS NULL OR retry_at <= ?))
                          OR (retry_at IS NOT NULL AND retry_at <= ?))
                   ORDER BY next_run_at ASC""",
                (now, now, now),
            ).fetchall()
            due: List[Dict[str, Any]] = []
            for r in rows:
                stype = r["schedule_type"]
                retry_due = r["retry_at"] is not None and r["retry_at"] <= now
                # A once job's next_run_at stays in the past forever after
                # its first (and only) occurrence, so "next_run_at <= now"
                # can never mean a fresh occurrence for it: any poll of a
                # once job with a due retry IS the retry. For recurring
                # jobs, a due retry is a retry only while the next
                # occurrence is still in the future; otherwise the fresh
                # occurrence subsumes it (see below). A job whose budget
                # is spent (Run 105) is the third case: the exhausting
                # claim deliberately leaves next_run_at where it was, so
                # a stale past value can never mean a fresh occurrence
                # for it either — any due retry of an exhausted job IS
                # its retry (its only remaining fire).
                max_runs = (
                    r["max_runs"] if "max_runs" in r.keys() else None
                )
                run_count = (
                    r["run_count"] if "run_count" in r.keys() else 0
                )
                is_retry_poll = retry_due and (
                    stype == "once"
                    or r["next_run_at"] > now
                    or is_exhausted(run_count, max_runs)
                )
                # Run budget (Run 105, OpenClaw cron maxRuns; spend
                # moved to fire time by Run 106): a job whose spent
                # count already reached its budget never fires again —
                # retire it here (disabled, like a spent one-shot)
                # instead of handing it to the loop. This is purely
                # defensive: the spend in _fire_job retires atomically
                # with the increment, a successful final retry retires
                # at once (Run 107), and update_cron_job retires when
                # the budget is lowered onto the count, so an enabled
                # job can only reach this state through a hand-edited
                # row or a final retry that failed for the last time
                # (its retry state is already clear — the spend
                # refuses any fire in between, so the job is dead
                # either way; this just makes the card say so). A due
                # retry is the one exception — it is the same
                # occurrence's re-attempt, already counted when it
                # first fired, so it still fires.
                if (
                    not is_retry_poll
                    and is_exhausted(run_count, max_runs)
                ):
                    logger.info(
                        "cron job retired: run budget spent (%s/%s runs) "
                        "(job id=%s title=%r)",
                        run_count,
                        max_runs,
                        r["id"],
                        r["title"],
                    )
                    conn.execute(
                        """UPDATE cron_jobs
                           SET enabled = 0,
                               retry_count = 0, retry_at = NULL
                           WHERE id = ?""",
                        (r["id"],),
                    )
                    continue
                due.append(dict(r))
                if is_retry_poll:
                    # Retry poll (Run 81): this is the same failed
                    # occurrence, not a new one — consume the retry slot
                    # without advancing next_run_at. The dict carries
                    # is_retry so the scheduler knows this attempt counts
                    # against the retry budget. A one-shot job is disabled
                    # again here (its retry re-enabled it): if this attempt
                    # fails and another retry is due, schedule_retry
                    # re-enables it; if it succeeds, the job must not sit
                    # enabled with a past next_run_at and fire again.
                    # Run 114: the claim stamps nothing — last_run_at
                    # means the last real fire, and a retry that is
                    # claimed but then skipped (active hours, race)
                    # never ran. A retry that does fire stamps through
                    # stamp_cron_job_last_run in _fire_job.
                    due[-1]["is_retry"] = True
                    due[-1]["retry_at"] = None
                    conn.execute(
                        """UPDATE cron_jobs
                           SET retry_at = NULL,
                               enabled = CASE WHEN schedule_type = 'once' THEN 0 ELSE enabled END
                           WHERE id = ?""",
                        (r["id"],),
                    )
                elif stype == "once":
                    # A one-shot is consumed by the claim itself (its
                    # only occurrence is now): disable it so it can
                    # never fire a second time. Its run of the budget
                    # is NOT spent here — the scheduler spends it in
                    # _fire_job when the job actually fires (Run 106),
                    # so a one-shot the active-hours gate skips is
                    # recorded as skipped with its budget untouched.
                    # (The one-shot itself is still gone — it has no
                    # next occurrence to wait for — only its budget
                    # count is no longer charged for a fire that never
                    # happened.) Run 114: the claim stamps nothing —
                    # last_run_at means the last real fire, and a
                    # one-shot the gate skips (or that loses the race)
                    # never ran; it stamps only when _fire_job spends
                    # it in mark_cron_job_fired.
                    conn.execute(
                        "UPDATE cron_jobs SET enabled = 0 WHERE id = ?",
                        (r["id"],),
                    )
                else:
                    try:
                        nxt = compute_next_run_ms(
                            stype,
                            r["schedule_value"],
                            now,
                            timezone=r["timezone"] if "timezone" in r.keys() else None,
                            # Schedule-level stagger (Run 84): the advance
                            # keeps the job's own deterministic offset, so
                            # a top-of-hour job fires at :00 + offset every
                            # occurrence, not just the first one.
                            job_id=r["id"],
                            stagger_ms=r["stagger_ms"] if "stagger_ms" in r.keys() else None,
                        )
                        conn.execute(
                            "UPDATE cron_jobs SET next_run_at = ? WHERE id = ?",
                            (nxt, r["id"]),
                        )
                        # Run 111 (Run 109 limitation (86)): the dict
                        # carries the value the claim advanced the job
                        # to, so a later restore can tell the claim's
                        # own write from a later owner edit — the
                        # restore is a compare-and-swap on this value
                        # (see restore_cron_job_claim). The dict's
                        # next_run_at stays the pre-advance value,
                        # as before.
                        due[-1]["claimed_next_run_at"] = nxt
                        # Run budget (Run 106): the claim advances the
                        # schedule but spends NOTHING — the run is spent
                        # in _fire_job when the job actually fires, so
                        # an occurrence the active-hours gate skips (or
                        # one that loses the already-running race) never
                        # charges the budget. Run 114 applies the same
                        # split to last_run_at: the claim stamps nothing
                        # either — it stamps only when _fire_job spends
                        # the fire in mark_cron_job_fired. The dict the
                        # loop fires from therefore carries the pre-claim
                        # count; the spend updates the row, not this dict.
                    except Exception:
                        # A broken schedule disables the job; the
                        # stamp stays untouched — the job never ran
                        # (Run 114: only a fire stamps last_run_at).
                        conn.execute(
                            "UPDATE cron_jobs SET enabled = 0 WHERE id = ?",
                            (r["id"],),
                        )
                    if retry_due:
                        # Same subsumption as the once branch above.
                        due[-1]["retry_count"] = 0
                        due[-1]["retry_at"] = None
                        conn.execute(
                            "UPDATE cron_jobs SET retry_count = 0, retry_at = NULL WHERE id = ?",
                            (r["id"],),
                        )
        return due

    def build_context_snapshot(self, query: str = "") -> str:
        profile = self.get_profile()
        recent = (self.search_memories(query, limit=6, use_api_embedding=False)
                  if query.strip() else self.list_recent_memories(limit=12))
        jobs = self.list_cron_jobs(include_disabled=False)[:6]
        lines = []
        if profile:
            lines.append("User Profile Facts: " + "; ".join(f"{k}={v}" for k, v in profile.items()))
        if recent:
            lines.append("Relevant Memories:" if query.strip() else "Recent/Important Memories:")
            for m in recent:
                lines.append(f"- [{m['category']}] {m['content']}")
        if jobs:
            lines.append("Upcoming Reminders / Cron Jobs:")
            for j in jobs:
                lines.append(f"- #{j['id']} {j['title']} ({j['schedule_type']} @ {j['nextRunFormatted']})")
        if self.intelligence_engine is not None:
            try:
                intel_ctx = self.intelligence_engine.build_agent_context(query=query)
                if intel_ctx:
                    lines.append(intel_ctx)
            except Exception:
                pass
        return "\n".join(lines)
