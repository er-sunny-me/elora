import logging
import threading
import time
from datetime import datetime
from typing import Any, Callable, Dict, Optional

try:
    import winsound
except Exception:
    winsound = None

from src.memory.active_hours import is_within_active_hours, parse_active_hours
from src.memory.cron_events import job_event_payload
from src.memory.cron_timezone import now_in_timezone, resolve_timezone
from src.memory.cron_retry import (
    MAX_RETRIES,
    OUTCOME_FAILED,
    OUTCOME_RETRY_SCHEDULED,
    classify_trigger_failure,
    retry_delay_sec,
)
from src.memory.memory_store import MemoryVectorStore

logger = logging.getLogger(__name__)

# Outcome recorded in cron_runs when a one-shot job's only occurrence
# falls outside its active-hours window (the store already disabled it).
SKIPPED_OUTSIDE_ACTIVE_HOURS = "skipped_outside_active_hours"

#: Cron job lifecycle hook events — the canonical names live in
#: ``src/memory/cron_events.py`` (Run 86); they are re-exported here
#: so existing imports keep working. OpenClaw has no cron hook events
#: — its cron failures go to failure alerts (``src/cron/
#: failure-notification-text.ts``) and webhooks (``cron:run-outcome-
#: notice``) instead — so these names are Elora's own, in the same
#: ``family:thing:verb`` shape as the rest of KNOWN_EVENTS. A hook may
#: subscribe to any one of them, or to the ``cron:*`` family.
#:
#: (Re-exported from cron_events: CRON_JOB_TRIGGERED, CRON_JOB_SKIPPED,
#: CRON_JOB_RETRY, CRON_JOB_FAILED. The CRUD events CRON_JOB_CREATED /
#: CRON_JOB_UPDATED / CRON_JOB_DELETED live there too; the store fires
#: them — see ``src/memory/memory_store.py``.)
from src.memory.cron_events import (  # noqa: F401  (re-exported)
    CRON_JOB_FAILED,
    CRON_JOB_RETRY,
    CRON_JOB_SKIPPED,
    CRON_JOB_TRIGGERED,
)
#: Skip reason for an active-hours skip (the only skip reason so far).
SKIP_REASON_OUTSIDE_ACTIVE_HOURS = "outside_active_hours"


class PcCronScheduler:
    def __init__(
        self,
        store: MemoryVectorStore,
        on_trigger: Callable[[Dict[str, Any]], None],
        poll_interval_sec: float = 5.0,
        now_fn: Optional[Callable[[], datetime]] = None,
        on_permanent_failure: Optional[Callable[[Dict[str, Any], Optional[str], int], None]] = None,
        on_event: Optional[Callable[[str, Dict[str, Any]], None]] = None,
    ):
        self.store = store
        self.on_trigger = on_trigger
        self.poll_interval_sec = poll_interval_sec
        # Injectable clock (tests pin a fixed time); default is wall-clock now.
        self._now_fn = now_fn or datetime.now
        # Called (best-effort) when a job fails permanently or exhausts its
        # retries: (job, failure category or None, attempts made). The app
        # wires this to a dashboard toast + log line so the owner hears
        # about a dead reminder instead of it vanishing silently.
        self.on_permanent_failure = on_permanent_failure
        # Called (best-effort) with (event, payload) for every cron job
        # lifecycle event — triggered / skipped / retry / failed (Run 85).
        # The app wires this to the hook registry's fire-and-forget
        # dispatch, so a slow hook can never delay the poll thread. The
        # scheduler never imports the registry itself: this stays a plain
        # callback, like on_trigger and on_permanent_failure.
        self.on_event = on_event
        self._running = False
        self._thread: threading.Thread | None = None
        self._lifecycle_lock = threading.Lock()

    # -- hook events (Run 85; every call is best-effort) ------------

    @staticmethod
    def _job_payload(job: Dict[str, Any], **extra: Any) -> Dict[str, Any]:
        """A hook payload for ``job``: identity + outcome fields only.

        Delegates to the shared builder in ``cron_events`` (Run 86) so
        the scheduler and the store can never drift apart on what a
        hook is allowed to see — the instruction text stays out.
        """
        return job_event_payload(job, **extra)

    def _emit_event(self, event: str, payload: Dict[str, Any]) -> None:
        """Fire one lifecycle event at ``on_event``; never raises.

        A throwing event sink must not kill the poll loop or the rest
        of the batch — the event is a side channel, the job outcome in
        cron_runs is the record of truth.
        """
        if self.on_event is None:
            return
        try:
            self.on_event(event, payload)
        except Exception:
            logger.exception(
                "cron lifecycle event %r failed (job id=%s); continuing",
                event,
                payload.get("jobId"),
            )

    # -- retry bookkeeping (Run 81; every call is best-effort) --------

    def _record_run(self, job_id: Any, outcome: str) -> None:
        try:
            self.store.record_cron_run(job_id, outcome)
        except Exception:
            logger.exception(
                "cron scheduler could not record run outcome %r (job id=%s)",
                outcome,
                job_id,
            )

    def _clear_retry(self, job_id: Any) -> None:
        try:
            clear = getattr(self.store, "clear_retry", None)
            if clear is not None:
                clear(job_id)
        except Exception:
            logger.exception(
                "cron scheduler could not clear retry state (job id=%s)", job_id
            )

    def _disable_job(self, job_id: Any) -> None:
        # Run 86: the store's public toggle_cron_job emits
        # cron:job:updated — a user-facing mutation event. A disable
        # here is scheduler bookkeeping (final failure), already
        # covered by the cron:job:failed event, so it goes through the
        # store's event-free internal setter when the store has one;
        # pre-Run-86 store doubles only have toggle_cron_job, which
        # never emits on its own anyway.
        try:
            setter = getattr(self.store, "_update_cron_job_enabled", None)
            if setter is not None:
                setter(job_id, False)
            else:
                toggle = getattr(self.store, "toggle_cron_job", None)
                if toggle is not None:
                    toggle(job_id, False)
        except Exception:
            logger.exception(
                "cron scheduler could not disable failed job (job id=%s)", job_id
            )

    def _alert_permanent_failure(
        self, job: Dict[str, Any], category: Optional[str], attempts: int
    ) -> None:
        if self.on_permanent_failure is None:
            return
        try:
            self.on_permanent_failure(job, category, attempts)
        except Exception:
            logger.exception(
                "cron permanent-failure callback failed (job id=%s title=%r)",
                job.get("id"),
                job.get("title"),
            )

    def _handle_trigger_failure(self, job: Dict[str, Any], exc: BaseException) -> None:
        """Decide retry vs final failure after on_trigger raised (Run 81).

        Retries already used = the job's stored ``retry_count`` (0 on the
        first failure). A transient failure with budget left queues a
        retry with exponential backoff and records
        ``failed_retry_scheduled``; anything else is final: record
        ``failed``, disable a one-shot job (it has no next occurrence),
        and alert the owner via ``on_permanent_failure``.
        """
        error_text = f"{type(exc).__name__}: {exc}"
        hint = classify_trigger_failure(error_text)
        try:
            retries_used = int(job.get("retry_count") or 0)
        except (TypeError, ValueError):
            retries_used = 0
        if hint["retryable"] and retries_used < MAX_RETRIES:
            # Run 83: the delay is staggered per (job, attempt), so jobs
            # that failed together do not retry at the exact same second
            # and re-trigger the same rate limit. Deterministic — the
            # stored retry_at stays exact.
            delay_sec = retry_delay_sec(retries_used + 1, job_id=job.get("id"))
            try:
                schedule = getattr(self.store, "schedule_retry", None)
                if schedule is None:
                    raise AttributeError("store has no schedule_retry")
                new_count = schedule(job["id"], delay_sec * 1000)
            except Exception:
                # The retry could not be persisted — do not pretend it
                # will happen. Fall through to final-failure handling.
                logger.exception(
                    "cron job retry could not be scheduled (job id=%s title=%r); "
                    "treating as final failure",
                    job.get("id"),
                    job.get("title"),
                )
            else:
                if new_count is not None:
                    logger.warning(
                        "cron job trigger failed (%s); retry %d/%d in %ds "
                        "(job id=%s title=%r)",
                        hint["category"],
                        new_count,
                        MAX_RETRIES,
                        delay_sec,
                        job.get("id"),
                        job.get("title"),
                    )
                    self._record_run(job["id"], OUTCOME_RETRY_SCHEDULED)
                    self._emit_event(
                        CRON_JOB_RETRY,
                        self._job_payload(
                            job,
                            category=hint["category"],
                            attempt=new_count,
                            delaySec=delay_sec,
                        ),
                    )
                    return
                logger.warning(
                    "cron job trigger failed (%s) but the job is gone "
                    "(job id=%s title=%r); no retry possible",
                    hint["category"],
                    job.get("id"),
                    job.get("title"),
                )
                # The job was deleted between poll and failure: there is
                # nothing to record or alert about — its failure is moot.
                return
        attempts = retries_used + 1
        logger.error(
            "cron job failed permanently (%s) after %d attempt(s) "
            "(job id=%s title=%r): %s",
            hint["category"] or "permanent",
            attempts,
            job.get("id"),
            job.get("title"),
            error_text,
        )
        self._record_run(job["id"], OUTCOME_FAILED)
        self._emit_event(
            CRON_JOB_FAILED,
            self._job_payload(
                job, category=hint["category"], attempts=attempts
            ),
        )
        if str(job.get("schedule_type")) == "once":
            self._disable_job(job["id"])
        self._clear_retry(job["id"])
        self._alert_permanent_failure(job, hint["category"], attempts)

    def start(self) -> None:
        with self._lifecycle_lock:
            self._start_locked()

    def _start_locked(self) -> None:
        if self._running:
            return
        # A previous thread may still be finishing (stop() timed out while
        # a trigger was running). Never run two poll loops at once — that
        # would fire the same due job twice.
        if self._thread is not None and self._thread.is_alive():
            logger.warning("cron scheduler start() ignored: previous thread still running")
            return
        self._running = True
        self._thread = threading.Thread(target=self._loop, daemon=True, name="RosePcCronThread")
        self._thread.start()

    def stop(self, timeout: Optional[float] = 5.0) -> None:
        """Stop polling and wait for the loop thread to finish.

        Waits up to ``timeout`` seconds (default 5s); ``None`` waits
        forever. If the wait times out because a trigger is still running,
        the thread reference is kept so a later ``start()`` refuses to
        double-start — the old thread exits on its own once the trigger
        returns and the loop sees ``_running`` is False.
        """
        with self._lifecycle_lock:
            self._running = False
            thread = self._thread
            if thread is not None and thread is not threading.current_thread():
                thread.join(timeout)
                if not thread.is_alive():
                    self._thread = None

    def _loop(self) -> None:
        while self._running:
            try:
                due = self.store.poll_due_jobs()
            except Exception:
                # Poll failures must be visible: a store error used to be
                # swallowed silently and the scheduler looked dead.
                logger.exception("cron scheduler poll failed")
                due = []
            # No _running check here on purpose: the batch was already
            # polled and marked run/disabled by the store, so stopping
            # mid-batch must not drop the remaining jobs.
            for job in due:
                # Active-hours gate (Run 80, OpenClaw cron activeHours):
                # checked at fire time, against the clock now — a job whose
                # due time fell inside the window but is only polled after
                # the window closed must not fire late at night. Recurring
                # jobs need nothing else: poll_due_jobs() already advanced
                # next_run_at, so the job simply waits for its next
                # occurrence. A one-shot job has no next occurrence (poll
                # already disabled it), so the skip is recorded in
                # cron_runs — otherwise it would vanish without a trace.
                # A stored window that no longer parses (hand-edited DB)
                # fails OPEN with a warning: a corrupt string must not
                # silently kill a job forever.
                window_raw = job.get("active_hours")
                window = None
                if window_raw:
                    try:
                        window = parse_active_hours(window_raw)
                    except ValueError:
                        logger.warning(
                            "cron job has invalid stored active_hours %r "
                            "(job id=%s); treating as unrestricted",
                            window_raw,
                            job.get("id"),
                        )
                # The window is read in the job's timezone (Run 82,
                # OpenClaw activeHours.timezone): "now" is converted to
                # that zone first; a stored zone that cannot be resolved
                # on this machine fails OPEN to local time with a warning,
                # same as a corrupt window.
                job_tz = job.get("timezone")
                if window is not None and job_tz and resolve_timezone(job_tz) is None:
                    logger.warning(
                        "cron job has unknown stored timezone %r "
                        "(job id=%s); treating active hours as local time",
                        job_tz,
                        job.get("id"),
                    )
                if window is not None and not is_within_active_hours(
                    window[0], window[1], now_in_timezone(job_tz, self._now_fn())
                ):
                    logger.info(
                        "cron job skipped: outside active hours %s "
                        "(job id=%s title=%r)",
                        window_raw,
                        job.get("id"),
                        job.get("title"),
                    )
                    if job.get("is_retry"):
                        # The pending retry is swallowed by policy, not by
                        # failure — reset its count so the next real failure
                        # starts from a clean budget.
                        self._clear_retry(job["id"])
                    if str(job.get("schedule_type")) == "once":
                        self._record_run(job["id"], SKIPPED_OUTSIDE_ACTIVE_HOURS)
                    # Run 85: a recurring skip used to leave no trace at
                    # all except this log line (Run 80 limitation (29));
                    # now every skip — once or recurring — is visible to
                    # hooks, which can log it, count it, or nudge the
                    # owner about a window that keeps swallowing a job.
                    self._emit_event(
                        CRON_JOB_SKIPPED,
                        self._job_payload(
                            job,
                            reason=SKIP_REASON_OUTSIDE_ACTIVE_HOURS,
                            activeHours=window_raw,
                        ),
                    )
                    continue
                try:
                    if winsound is not None:
                        try:
                            winsound.MessageBeep(winsound.MB_ICONEXCLAMATION)
                        except Exception:
                            pass
                    self.on_trigger(job)
                except Exception as exc:
                    # One crashing job must not kill the rest of the batch.
                    # Run 81: a failed occurrence is no longer lost — a
                    # transient failure queues a bounded retry, a permanent
                    # one (or an exhausted budget) is recorded + alerted.
                    # Success recording stays with on_trigger (app.py
                    # records the real outcome); only failures are recorded
                    # here, because on_trigger never gets to record them.
                    self._handle_trigger_failure(job, exc)
                else:
                    # The trigger ran: a hook watching cron jobs now sees
                    # the fire (Run 85) — success recording itself stays
                    # with on_trigger (app.py records the real outcome).
                    self._emit_event(
                        CRON_JOB_TRIGGERED, self._job_payload(job)
                    )
                    if job.get("is_retry"):
                        # The retry landed: reset the budget so the next
                        # failure starts clean.
                        self._clear_retry(job["id"])
            # Sleep in 0.5s slices so stop() is noticed quickly. At least
            # one slice: a sub-0.5s poll interval used to sleep zero times
            # and busy-spin the loop.
            for _ in range(max(1, int(self.poll_interval_sec * 2))):
                if not self._running:
                    break
                time.sleep(0.5)
