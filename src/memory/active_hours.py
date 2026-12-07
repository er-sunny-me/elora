"""Active-hours windows for cron jobs (OpenClaw cron activeHours, adapted).

OpenClaw lets each cron job declare an ``activeHours`` window
(``src/cron/active-hours.ts`` in the local clone
``~/workspace/agent-refs/openclaw``, MIT-licensed): the job may only fire
inside that local-time window. Elora's own implementation — same idea,
Elora's shape:

- A window is stored on the job as one string, ``"HH:MM-HH:MM"``
  (``"22:00-06:00"`` for an overnight window, ``"24:00"`` allowed as the
  end for a window that runs to midnight).
- The window is in the PC's local time unless the job carries a
  ``timezone`` (Run 82, ``src/memory/cron_timezone.py``): then the
  window — and the schedule's wall clock — are read in that IANA zone.
  This module itself stays zone-free; the scheduler converts "now"
  into the job's zone before calling :func:`is_within_active_hours`.
- Start is inclusive, end is exclusive — a job due at exactly the end
  minute waits for the next occurrence.
- A zero-length window (start == end) is refused at creation time.
  OpenClaw treats it as "never active"; Elora refuses it instead, so a
  job can never be created that silently never fires.
- This module is pure (stdlib only) and knows nothing about schedules or
  the store; the schedule-reachability check lives in
  ``memory_store.can_schedule_reach_active_hours`` next to the schedule
  parsers it needs.
"""

import re
from datetime import datetime, time, timedelta
from typing import Optional, Tuple

__all__ = [
    "parse_active_hours",
    "format_active_hours",
    "is_minute_in_window",
    "is_within_active_hours",
    "next_window_open",
]

# "HH:MM" with 1-2 digit hours; the end also accepts "24:00".
_TIME_RE = re.compile(r"^(\d{1,2}):(\d{2})$")
DAY_MINUTES = 24 * 60


def _parse_time(text: str, *, allow_24: bool) -> int:
    """One "HH:MM" side -> minutes since midnight. Raises ValueError."""
    m = _TIME_RE.match(text.strip())
    if not m:
        raise ValueError(f"Invalid time (expected HH:MM): {text!r}")
    hh, mm = int(m.group(1)), int(m.group(2))
    max_hour = 24 if allow_24 else 23
    if hh > max_hour or mm > 59 or (hh == 24 and mm != 0):
        raise ValueError(f"Invalid time (expected HH:MM): {text!r}")
    return hh * 60 + mm


def parse_active_hours(value: Optional[str]) -> Optional[Tuple[int, int]]:
    """Parse an active-hours window string -> (start_min, end_min).

    Returns ``None`` for None/blank (no restriction). Raises ValueError
    for a malformed window or a zero-length window (start == end).
    """
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"Invalid activeHours (expected 'HH:MM-HH:MM'): {value!r}")
    text = value.strip()
    if not text:
        return None
    parts = text.split("-", 1)
    if len(parts) != 2:
        raise ValueError(f"Invalid activeHours (expected 'HH:MM-HH:MM'): {value!r}")
    start = _parse_time(parts[0], allow_24=False)
    end = _parse_time(parts[1], allow_24=True)
    if start == end:
        raise ValueError(
            f"Invalid activeHours: zero-length window never fires: {value!r}"
        )
    return (start, end)


def format_active_hours(start_min: int, end_min: int) -> str:
    """(start_min, end_min) -> the stored "HH:MM-HH:MM" form."""

    def _fmt(total: int) -> str:
        return f"{total // 60:02d}:{total % 60:02d}"

    return f"{_fmt(start_min)}-{_fmt(end_min)}"


def is_minute_in_window(minute: int, start_min: int, end_min: int) -> bool:
    """Minute-of-day inside the window? Start inclusive, end exclusive.

    Overnight windows (start > end, e.g. 22:00-06:00) wrap past midnight.
    """
    if start_min <= end_min:
        return start_min <= minute < end_min
    return minute >= start_min or minute < end_min


def is_within_active_hours(
    start_min: int, end_min: int, when: datetime
) -> bool:
    """Local wall-clock datetime inside the window?"""
    return is_minute_in_window(when.hour * 60 + when.minute, start_min, end_min)


def next_window_open(start_min: int, when: datetime) -> datetime:
    """Next naive wall-clock datetime when the window opens (Run 110).

    ``when`` is a wall-clock datetime in the job's zone (naive — the
    zone is applied by the caller when it converts to epoch). The
    window opens at its start minute, so the end minute never matters
    here: if the window opens later today, that opening is returned,
    otherwise tomorrow's opening. Overnight windows work the same way
    (22:00-06:00 at 07:00 opens today at 22:00; at 12:00 the same).
    If ``when`` is already inside the window the *next* opening is
    returned (tomorrow for a normal window) — the caller only asks
    after a skip, so this is a guard, not a path. The result is
    always strictly later than ``when`` (same-day start is later by
    minutes, tomorrow's start by a day), so retrying from the result
    always moves forward a day.
    """
    if when.hour * 60 + when.minute < start_min:
        day = when.date()
    else:
        day = when.date() + timedelta(days=1)
    return datetime.combine(day, time(start_min // 60, start_min % 60))
