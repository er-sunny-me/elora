"""Cron trigger-failure retry policy (Run 81, OpenClaw cron retry-hint).

When a scheduled job's trigger raises, Elora used to lose that occurrence
forever: ``poll_due_jobs()`` had already advanced the job (or disabled a
one-shot job), and the scheduler only logged the exception. OpenClaw's cron
layer classifies the failure first (``src/cron/retry-hint.ts`` — a bare 5xx
number in prose is *not* a server error) and only retries transient
failures; permanent ones fail fast, and repeated failures alert the owner
(``src/cron/failure-notification-text.ts`` / failure-alert service).

This module is the pure, stdlib-only core of that policy:

* :func:`classify_trigger_failure` — transient or permanent, with a
  category (``rate_limit`` / ``overloaded`` / ``network`` / ``timeout`` /
  ``server_error``), from the exception (type name + message) or a plain
  error string.
* :func:`retry_delay_sec` — bounded exponential backoff for the next retry
  attempt (30s, 60s, 120s, ... capped at 15 minutes), with a
  deterministic per-job stagger (Run 83, OpenClaw ``src/cron/stagger.ts``):
  several jobs failing together no longer retry at the exact same second.
  The stagger is a stable hash of ``(job id, attempt)``, so the same job
  always waits the same time for the same attempt — the dashboard can
  still show the exact next-retry time, and a restart changes nothing.
  Without a job id the old exact ladder is returned (back-compatible).

The durable part (retry counters / next-retry time) lives in the store
(``MemoryVectorStore.schedule_retry`` / ``clear_retry``); the scheduler
(``PcCronScheduler``) owns the decision. Nothing here touches the DB or
the network, so it is unit-testable without a store.
"""

import hashlib
import re
from typing import Any, Dict, Optional

# How many times a failed occurrence is retried before it is final.
MAX_RETRIES = 3

# Backoff ladder: attempt 1 waits this long, then doubles each time.
RETRY_BASE_SEC = 30
RETRY_MAX_SEC = 900  # 15 minutes

# Stagger window (Run 83): a job's retry waits the ladder delay +/- this
# fraction. 25% keeps every retry recognisably on its ladder rung (attempt
# 1: 22-37s, attempt 2: 45-75s, attempt 3: 90-150s) while spreading jobs
# that failed together across a ~15s / ~30s / ~60s window. OpenClaw's
# stagger is a flat up-to-5-minute window on top-of-hour schedules; Elora
# staggers retries instead, because that is where simultaneous firing
# actually hurts here — one rate-limit event failing five jobs at once.
DEFAULT_JITTER_FRAC = 0.25
MAX_JITTER_FRAC = 0.5

# Outcomes recorded in cron_runs (see MemoryVectorStore.record_cron_run).
OUTCOME_FAILED = "failed"
OUTCOME_RETRY_SCHEDULED = "failed_retry_scheduled"

# Categories mirror OpenClaw's CronRetryOn. A failure that matches none of
# these is permanent: retrying it would only repeat the same error.
CATEGORIES = ("rate_limit", "overloaded", "network", "timeout", "server_error")


def _compile(pattern: str) -> "re.Pattern[str]":
    return re.compile(pattern, re.IGNORECASE)


# Rate limiting: a 429 only counts with HTTP/status context (or as the whole
# message), plus the plain phrases. "429 requests served today" is not a
# rate-limit signal.
_RATE_LIMIT = _compile(
    r"rate[ _-]?limit(?:ed|ing)?|too many requests|"
    r"quota[ _-]?(?:exceeded|exhausted|depleted|reached)|"
    r"tokens per day|"
    r"\b(?:https?|status(?:[ _-]?code)?|response(?:[ _-]?code)?|http(?:[ _-]?status)?|api[ _-]?error)\b[^0-9]{0,6}429\b|"
    r"^\s*429\s*$"
)

# Overload: the provider is up but busy. "try again later" on its own is too
# vague to trust — it needs an overload word next to it.
_OVERLOADED = _compile(
    r"overloaded(?:_error)?|capacity exceeded|high demand|"
    r"temporar(?:ily|y) overloaded|server (?:is )?busy|"
    r"\b(?:https?|status(?:[ _-]?code)?|response(?:[ _-]?code)?|http(?:[ _-]?status)?|api[ _-]?error)\b[^0-9]{0,6}529\b|"
    r"^\s*529\s*$"
)

# Network: transport broke before/while reaching the other side. Word
# boundaries matter: "socket" inside a longer word is not a signal.
_NETWORK = _compile(
    r"\b(?:econnreset|econnrefused|eai_again|enetdown|enetunreach|ehostunreach|"
    r"ehostdown|enetreset|epipe|etimedout)\b|"
    r"fetch failed|network (?:error|unreachable|failure)|connection (?:reset|refused|aborted|timed out)|connection ?error|"
    r"temporary failure in name resolution|name resolution (?:failed|timed out)|"
    r"\bsocket (?:closed|error|hang up|reset)\b"
)

_TIMEOUT = _compile(r"\btimeout\b|timed out|etimedout|stalled before execution start")

# Server errors: OpenClaw's hard-won lesson — a bare 5xx-looking number in
# prose ("context limit 512 exceeded", "exited with 503 lines", "pid 511
# killed") is NOT a server error. A 5xx counts only with HTTP/status
# context, next to a canonical 5xx phrase, or as the whole message.
_SERVER_ERROR = _compile(
    r"\b(?:https?|status(?:[ _]code)?|response(?:[ _]code)?|http(?:[ _]status)?)\b[\s:=#\"']{0,4}5\d{2}\b|"
    r"\b5\d{2}\b[\s:)\].,-]*(?:internal server error|server error|bad gateway|service unavailable|gateway time-?out)\b|"
    r"\binternal server error\b|\bbad gateway\b|\bservice unavailable\b|\bgateway time-?out\b|"
    r"\b5xx\b|^\s*5\d{2}\s*$"
)

_TRANSIENT_PATTERNS = (
    ("rate_limit", _RATE_LIMIT),
    ("overloaded", _OVERLOADED),
    ("network", _NETWORK),
    ("timeout", _TIMEOUT),
    ("server_error", _SERVER_ERROR),
)


def _error_text(error: Any) -> str:
    """Text the patterns match against: type name + message.

    The type name is included twice — raw and with camelCase split — so a
    bare ``TimeoutError()`` (no message) still classifies as a timeout and
    a bare ``ConnectionResetError()`` still classifies as a network failure.
    Without the split form, ``\\btimeout\\b`` cannot match ``TimeoutError``
    (the word boundary fails before ``Error``).
    """
    if isinstance(error, BaseException):
        name = type(error).__name__
        spaced = re.sub(r"(?<=[a-z])(?=[A-Z])", " ", name)
        return f"{name} {spaced}: {error}".strip()
    return str(error)


def classify_trigger_failure(error: Any) -> Dict[str, Optional[Any]]:
    """Classify a trigger failure as retryable (transient) or permanent.

    ``error`` may be an exception (type name + message are both read, so a
    bare ``TimeoutError`` with no message still classifies) or a plain
    string. Returns ``{"retryable": bool, "category": str | None}``.
    Anything unrecognised — bad input, a bug in the job, billing, an empty
    message — is permanent: retrying it would only repeat the same error.
    """
    if error is None:
        return {"retryable": False, "category": None}
    text = _error_text(error)
    if not text.strip():
        return {"retryable": False, "category": None}
    for category, pattern in _TRANSIENT_PATTERNS:
        if pattern.search(text):
            return {"retryable": True, "category": category}
    return {"retryable": False, "category": None}


def _stagger_fraction(job_id: Any, attempt: int) -> float:
    """Deterministic stagger in [-1.0, +1.0] for one (job, attempt) pair.

    SHA-256 of ``"<job_id>:<attempt>"`` — stable across processes and
    restarts, uniform enough that different jobs spread across the window
    instead of clustering. ``str(job_id)`` is used so an int id, a string
    id, or any other id shape all work; it cannot raise for normal ids.
    """
    digest = hashlib.sha256(f"{job_id}:{attempt}".encode("utf-8")).digest()
    value = int.from_bytes(digest[:8], "big")
    return (value / (2 ** 64)) * 2.0 - 1.0


def retry_delay_sec(
    attempt: int,
    base_sec: float = RETRY_BASE_SEC,
    max_sec: float = RETRY_MAX_SEC,
    job_id: Any = None,
    jitter_frac: float = DEFAULT_JITTER_FRAC,
) -> int:
    """Seconds to wait before retry ``attempt`` (1-based).

    Exponential backoff — ``base * 2**(attempt-1)``, capped at ``max_sec``.
    Attempt 0 or below (and non-numeric garbage) means "first retry", so it
    returns the base delay instead of raising: a bad attempt number must
    never block a retry from being scheduled.

    With a ``job_id`` the delay is staggered by up to ``jitter_frac`` of
    the ladder value (default +/-25%), deterministically per (job,
    attempt): the same job retries after the same delay every time, so the
    stored ``retry_at`` stays exact and restart-stable. Without a job id
    the exact ladder is returned, as before. The stagger is applied
    before the cap, so a staggered delay never exceeds ``max_sec``, and
    the result is always at least 1 second.
    """
    try:
        attempt = int(attempt)
    except (TypeError, ValueError):
        attempt = 1
    if attempt < 1:
        attempt = 1
    try:
        base = float(base_sec)
        cap = float(max_sec)
    except (TypeError, ValueError):
        base, cap = float(RETRY_BASE_SEC), float(RETRY_MAX_SEC)
    if base <= 0:
        base = float(RETRY_BASE_SEC)
    if cap <= 0:
        cap = float(RETRY_MAX_SEC)
    ladder = base * (2 ** (attempt - 1))
    if job_id is not None:
        try:
            frac = float(jitter_frac)
        except (TypeError, ValueError):
            frac = float(DEFAULT_JITTER_FRAC)
        if frac < 0:
            frac = 0.0
        if frac > MAX_JITTER_FRAC:
            frac = float(MAX_JITTER_FRAC)
        ladder = ladder * (1.0 + _stagger_fraction(job_id, attempt) * frac)
    return max(1, int(min(ladder, cap)))
