"""Schedule-level cron stagger (Run 84, OpenClaw ``src/cron/stagger.ts`` +
``src/cron/service/jobs-scheduling.ts``).

OpenClaw spreads recurring top-of-hour cron jobs across a window instead
of firing them all at :00 sharp: a top-of-hour cron expression gets a
default 5-minute stagger (``DEFAULT_TOP_OF_HOUR_STAGGER_MS``), an
explicit ``staggerMs`` overrides it, and ``staggerMs: 0`` means "run
exactly on schedule". Each job's offset inside the window is a stable
SHA-256 hash of its job id (``resolveStableCronOffsetMs``), so the same
job always fires at the same offset — restart-stable, and the dashboard
can still show the exact next-run time.

Elora had the retry half of this (Run 83: retry backoff staggered per
job) but recurring schedules still fired at the exact wall-clock minute
(Run 83 limitation (38)): five daily 09:00 jobs all triggered at
09:00:00 together. This module is the schedule half, adapted to Elora's
own schedule kinds:

* The default window applies to any *recurring* schedule whose
  wall-clock minute is exactly 0 — a cron expression with minute field
  ``"0"``, or a daily ``"HH:00"``. OpenClaw's default only covers cron
  expressions whose hour field has a wildcard (``0 * * * *``); Elora
  staggers ``0 9 * * *`` and daily ``09:00`` too, because the pile-up
  here is at the shared ``:00`` minute regardless of the hour pattern —
  most Elora jobs are once-a-day wall-clock jobs, not hourly ones.
* One-shot (``once``) and duration (``interval``) schedules never
  stagger: a one-shot has no recurring pile-up, and an interval has no
  wall-clock alignment to spread (same as OpenClaw's ``"at"`` kind).
* The offset is deterministic per (job id, window) — SHA-256 of the job
  id, first 8 bytes modulo the window — the same hash convention Run 83
  used for retry stagger. A job created with an explicit ``staggerMs``
  keeps that window; ``0`` means exact, as in OpenClaw.

The durable part (the per-job ``stagger_ms`` column) lives in the store
(``MemoryVectorStore``); ``compute_next_run_ms`` applies the offset with
OpenClaw's cursor-shift algorithm: shift the cursor back by the offset,
take the next unstaggered occurrence after it, add the offset back, and
if that slot already passed, advance past it and retry. Nothing here
touches the DB or the network, so it is unit-testable without a store.
"""

import hashlib
import re
from typing import Any, Optional

# Default anti-thundering-herd window for recurring top-of-hour
# schedules (OpenClaw's DEFAULT_TOP_OF_HOUR_STAGGER_MS): 5 minutes.
DEFAULT_TOP_OF_HOUR_STAGGER_MS = 5 * 60 * 1000

# A stagger window is meant to spread jobs across minutes, not hours: a
# window larger than this is almost certainly a mistake (e.g. seconds
# passed where milliseconds were meant), so creation refuses it instead
# of silently storing a nonsense window.
MAX_STAGGER_MS = 60 * 60 * 1000  # 1 hour

_HOUR_LIST_PART = re.compile(r"^(?:\d+|\d+-\d+)(?:/\d+)?$|^[*?](?:/\d+)?$")


def normalize_stagger_ms(raw: Any) -> Optional[int]:
    """Normalize an explicit stagger value to whole milliseconds.

    Accepts an int, a float (floored), or a numeric string — mirroring
    OpenClaw's ``normalizeCronStaggerMs`` (which also preserves zero as
    "run exactly on schedule" and floors negatives to 0). Returns
    ``None`` for anything unusable: ``None`` itself (no explicit value),
    a blank/non-numeric string, a bool, or a window larger than
    :data:`MAX_STAGGER_MS`. ``None`` means "no explicit stagger" — the
    caller resolves the default — it is not an error by itself; creation
    refuses only when a value *was* supplied but is unusable.
    """
    if raw is None:
        return None
    if isinstance(raw, bool):
        return None
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return None
        try:
            numeric = int(text)
        except ValueError:
            try:
                numeric = int(float(text))
            except ValueError:
                return None
    elif isinstance(raw, (int, float)):
        numeric = int(raw)
    else:
        return None
    if numeric < 0:
        numeric = 0
    if numeric > MAX_STAGGER_MS:
        return None
    return numeric


def _is_top_of_hour_cron_expr(expr: str) -> bool:
    """True when a 5-field cron expression fires at minute 0, recurring.

    OpenClaw's ``isRecurringTopOfHourCronExpr`` also requires the hour
    field to contain a wildcard; Elora drops that requirement (see the
    module docstring): ``0 9 * * *`` piles up at 09:00 exactly like
    ``0 * * * *`` piles up every hour. The minute field must be exactly
    ``"0"`` — a list (``"0,30"``) or step (``"*/15"``) is not a single
    top-of-hour slot — and the hour field must be a valid cron hour
    field (a list/range/step/wildcard), so garbage like ``"0 x * * *"``
    is not treated as staggered.
    """
    fields = expr.strip().split()
    if len(fields) != 5:
        return False
    minute_field, hour_field = fields[0], fields[1]
    if minute_field not in ("0", "00"):
        return False
    parts = hour_field.split(",")
    return all(_HOUR_LIST_PART.match(part) for part in parts) and bool(parts)


def is_top_of_hour_schedule(schedule_type: str, schedule_value: str) -> bool:
    """True when a recurring schedule fires at minute 0 of some hour.

    ``cron`` with a top-of-hour expression, or ``daily`` with
    ``"HH:00"``. ``once`` and ``interval`` never qualify, and neither
    does a malformed value — this never raises, so callers can ask
    before the schedule itself is validated (the plain next-run math
    still refuses bad values with ``ValueError``).
    """
    try:
        st = str(schedule_type or "").strip().lower()
        sv = str(schedule_value or "").strip()
    except Exception:
        return False
    if st == "cron":
        return _is_top_of_hour_cron_expr(sv)
    if st == "daily":
        m = re.match(r"^(\d{1,2}):(\d{2})$", sv)
        if not m:
            return False
        hh, mm = int(m.group(1)), int(m.group(2))
        return hh <= 23 and mm == 0
    return False


def resolve_default_stagger_ms(schedule_type: str, schedule_value: str) -> int:
    """Default stagger window (ms) for a schedule: 5 min at :00, else 0."""
    if is_top_of_hour_schedule(schedule_type, schedule_value):
        return DEFAULT_TOP_OF_HOUR_STAGGER_MS
    return 0


def resolve_effective_stagger_ms(
    schedule_type: str,
    schedule_value: str,
    stagger_ms: Any = None,
) -> int:
    """Effective stagger window (ms): explicit value wins, else default.

    An explicit value (including 0 = exact) always wins over the
    default; an unusable explicit value (garbage, over the max) falls
    back to the default instead of raising — creation validates
    separately and refuses those, while the scheduling path must never
    fail on a stored value.
    """
    explicit = normalize_stagger_ms(stagger_ms)
    if explicit is not None:
        return explicit
    return resolve_default_stagger_ms(schedule_type, schedule_value)


def stable_stagger_offset_ms(job_id: Any, stagger_ms: int) -> int:
    """Deterministic offset (ms) of one job inside its stagger window.

    SHA-256 of the job id, first 8 bytes modulo the window — the same
    hash convention Run 83 used for retry stagger, and OpenClaw's
    ``resolveStableCronOffsetMs`` (which uses the first 4 bytes). The
    offset is in ``[0, stagger_ms)``; a window of 0 or 1 ms has offset
    0 (OpenClaw's ``staggerMs <= 1`` rule). The same job always gets
    the same offset, so a stored ``next_run_at`` stays exact and a
    restart changes nothing. ``str(job_id)`` is used so int, string,
    or any other id shape works.
    """
    try:
        window = int(stagger_ms)
    except (TypeError, ValueError):
        return 0
    if window <= 1:
        return 0
    try:
        digest = hashlib.sha256(str(job_id).encode("utf-8")).digest()
    except Exception:
        return 0
    return int.from_bytes(digest[:8], "big") % window


def apply_stagger_to_next_run(
    base_next_ms,
    now_ms: int,
    offset_ms: int,
) -> int:
    """Shift one unstaggered next-run through the cursor-shift algorithm.

    ``base_next_ms`` is a callable taking a cursor (epoch ms) and
    returning the next unstaggered occurrence strictly after it
    (``compute_next_run_ms`` without stagger). Mirrors OpenClaw's
    ``computeStaggeredCronNextRunAtMs``: shift the cursor back by the
    offset, take the next base occurrence, add the offset back; if
    that slot already passed, advance past it and retry (at most 4
    attempts). The first attempt always lands in practice — the base
    occurrence is strictly after ``now - offset``, so base + offset is
    strictly after ``now`` — the loop is defensive parity with
    OpenClaw, and the fallback after it (next base occurrence after
    now, shifted) is unreachable in practice but never returns a past
    time.
    """
    if offset_ms <= 0:
        return base_next_ms(now_ms)
    cursor = max(0, now_ms - offset_ms)
    for _ in range(4):
        base = base_next_ms(cursor)
        shifted = base + offset_ms
        if shifted > now_ms:
            return shifted
        cursor = max(cursor + 1, base + 1000)
    # Unreachable in practice (see above), but never return a past time:
    # fall back to the next unstaggered occurrence after now, shifted.
    return base_next_ms(now_ms) + offset_ms
