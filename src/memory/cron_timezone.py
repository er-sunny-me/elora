"""Per-job timezones for cron jobs (OpenClaw cron ``tz`` / ``activeHours.timezone``, adapted).

OpenClaw lets each cron job carry its own IANA timezone (``src/cron/expression.ts``
``resolveCronTimezone`` + ``src/cron/active-hours.ts`` in the local clone
``~/workspace/agent-refs/openclaw``, MIT-licensed): the schedule's wall clock
and the active-hours window are both read in that zone, so a "09:00" job
means 09:00 in the job's zone, not in whatever zone the PC happens to sit
in. Elora's own implementation — same idea, Elora's shape:

- One ``timezone`` per job, stored as an IANA name (``"Asia/Kolkata"``,
  ``"America/New_York"``, ``"UTC"``). It governs BOTH the schedule's wall
  clock and the active-hours window — OpenClaw allows a separate
  ``activeHours.timezone``; Elora keeps one zone per job so the two can
  never disagree about what "now" means.
- ``None`` / blank means "PC local time", exactly as before — old jobs
  (``timezone`` NULL) behave identically.
- Creation validates the name: it must look like an IANA name AND resolve
  via :mod:`zoneinfo` when the platform has a tz database. On a platform
  without one (plain Windows Python ships no tz database — see the
  ``tzdata`` line in ``requirements.txt``) a shape-valid name is still
  accepted, because the name cannot be checked there; evaluation then
  fails OPEN to local time with a warning instead of killing the job.
- Wall-clock edge cases are handled honestly, not guessed:
  * A wall time that does not exist (spring-forward gap, e.g. 02:30 on
    2026-03-08 in America/New_York) never fires at the wrong instant —
    daily jobs skip to the next day, cron expressions skip that minute,
    and a one-time ISO time is refused at creation.
  * An ambiguous wall time (fall-back repeated hour) fires on its FIRST
    occurrence (``fold=0``), matching the usual cron convention.
- This module is pure (stdlib only) and knows nothing about schedules or
  the store; the schedule math lives in ``memory_store`` next to the
  parsers it needs.
"""

import re
from datetime import datetime, timezone
from typing import Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

__all__ = [
    "TZDATA_AVAILABLE",
    "normalize_timezone",
    "resolve_timezone",
    "wall_to_epoch_ms",
    "now_in_timezone",
]

# IANA zone names: "Area/City", "Area/Sub/City", "UTC", "Etc/GMT+5" ...
# Segments are alphanumerics plus _ + - . ; no empty segment, no "..".
_ZONE_RE = re.compile(r"^[A-Za-z0-9_+\-.]+(/[A-Za-z0-9_+\-.]+)*$")


def _platform_has_tzdata() -> bool:
    """Can this platform resolve even "UTC"? If not, no tz database exists
    here (plain Windows Python) and no name can be verified by resolving."""
    try:
        ZoneInfo("UTC")
        return True
    except ZoneInfoNotFoundError:
        return False


# Probed once at import: a missing tz database is a property of the
# platform, not of any one zone name.
TZDATA_AVAILABLE = _platform_has_tzdata()


def normalize_timezone(value: Optional[str]) -> Optional[str]:
    """Validate a per-job timezone -> the stored IANA name.

    Returns ``None`` for None/blank (PC local time, the old behaviour).
    Raises ValueError for a non-string, a malformed name, or — when this
    platform can resolve zones — a name the tz database does not know.
    The stored form is the name as given (stripped); IANA names are
    case-sensitive, so no case folding is applied.
    """
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"Invalid timezone (expected an IANA name): {value!r}")
    name = value.strip()
    if not name:
        return None
    if not _ZONE_RE.match(name) or ".." in name:
        raise ValueError(f"Invalid timezone (expected an IANA name): {value!r}")
    if TZDATA_AVAILABLE:
        try:
            ZoneInfo(name)
        except ZoneInfoNotFoundError:
            raise ValueError(f"Unknown timezone (not an IANA name): {name!r}")
    return name


def resolve_timezone(name: Optional[str]):
    """IANA name -> tzinfo, or ``None`` for local time / unresolvable.

    Never raises: a stored name that cannot be resolved on this machine
    (tzdata missing, hand-edited DB) fails OPEN to local time — the
    caller logs a warning, the job still fires.
    """
    if not name:
        return None
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        return None


def wall_to_epoch_ms(
    year: int,
    month: int,
    day: int,
    hour: int,
    minute: int,
    tz,
) -> Optional[int]:
    """Wall-clock fields in ``tz`` -> epoch ms, or ``None`` when that wall
    time does not exist (spring-forward gap).

    ``tz`` may be ``None`` for local time. Ambiguous wall times (fall-back
    repeated hour) resolve to their first occurrence (``fold=0``).
    """
    if tz is None:
        dt = datetime(year, month, day, hour, minute)
        return int(dt.timestamp() * 1000)
    candidate = datetime(year, month, day, hour, minute, tzinfo=tz)
    # Round-trip check: a nonexistent wall time comes back with different
    # wall fields once converted through UTC (zoneinfo silently applies
    # the pre-transition offset instead of raising).
    back = datetime.fromtimestamp(candidate.timestamp(), tz=timezone.utc).astimezone(tz)
    if (
        back.year != year
        or back.month != month
        or back.day != day
        or back.hour != hour
        or back.minute != minute
    ):
        return None
    return int(candidate.timestamp() * 1000)


def now_in_timezone(name: Optional[str], now_dt: Optional[datetime] = None) -> datetime:
    """``now`` as a wall-clock datetime in the job's timezone.

    ``now_dt`` is a naive local datetime (the scheduler's injectable
    clock); with no job timezone it is returned unchanged. With one, it
    is converted to that zone. An unresolvable zone returns the input
    unchanged (fail-open; the caller logs).
    """
    when = now_dt if now_dt is not None else datetime.now()
    tz = resolve_timezone(name)
    if tz is None:
        return when
    if when.tzinfo is None:
        # Naive local wall time -> attach the local zone, then convert.
        when = when.astimezone()
    return when.astimezone(tz)
