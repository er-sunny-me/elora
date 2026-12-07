import logging
import queue
import threading
import time
import uuid
from datetime import datetime
from typing import Any, Callable, Dict, Optional

try:
    import winsound
except Exception:
    winsound = None

from src.memory.active_hours import (
    is_within_active_hours,
    next_window_open,
    parse_active_hours,
)
from src.memory.cron_events import job_event_payload
from src.memory.cron_timezone import (
    now_in_timezone,
    resolve_timezone,
    wall_to_epoch_ms,
)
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
#: Skip reason when a poll occurrence loses the race to a run of the
#: same job that is already in flight (Run 89, manual run vs poll).
SKIP_REASON_ALREADY_RUNNING = "already_running"
#: Skip reason when a fire is refused because the job's run budget is
#: already spent (Run 107): a manual run spent the last run after the
#: poll claimed this occurrence, so the spend refused atomically and
#: the occurrence never runs as a (max+1)-th.
SKIP_REASON_BUDGET_EXHAUSTED = "budget_exhausted"
#: Outcome recorded in cron_runs when a one-shot job's only occurrence
#: is skipped because the same job is already running (Run 89). The
#: poll already consumed the one-shot, so without this row it would
#: vanish without a trace.
SKIPPED_ALREADY_RUNNING = "skipped_already_running"

#: How many finished manual-run records the scheduler keeps (Run 91).
#: The same cap applies to the durable rows (Run 92): the in-memory
#: cache and the SQLite table are pruned together, so the two can
#: never disagree about which runs exist. Queued/running records are
#: never pruned, only finished ones, so a burst of enqueues can never
#: lose a run that has not fired yet.
MAX_MANUAL_RUN_RECORDS = 50

#: How many not-yet-started manual runs of ONE job may wait in the
#: queue (Run 93). A second manual run of a job that is already
#: firing no longer gets refused — it queues behind the running one
#: (the serial worker fires it when the first finishes) — but the
#: queue is bounded per job: a stuck macro must not let a
#: double-click storm (or a looping agent tool) pile up unlimited
#: repeats of the same action. The running run does not count, only
#: the waiting ones. Past the cap the enqueue is refused with
#: reason ``"queue-full"`` and no record is created.
MAX_QUEUED_MANUAL_RUNS_PER_JOB = 3

#: How long a queued manual run waits for a run of the same job that
#: is already in flight (a poll fire, or a synchronous ``run_job_now``)
#: before giving up with reason ``"already-running"`` (Run 97).
#: OpenClaw only waits and retries on its on-exit path (``runOnExit``
#: waits for the active run with ``waitForCronJobRun``, then tries
#: once more); Elora's queued worker does the same for every queued
#: run — a "run now" the owner explicitly asked for should not die
#: just because the scheduled occurrence fired a second earlier.
#: 120s matches the agent tool's ``wait_for_manual_run`` timeout and
#: the dashboard's 120s poll, so a waiter never outlives the caller
#: that is watching it. A fire longer than that still ends honestly
#: as already-running — the wait only removes the race, it never
#: runs two fires of one job at once (``_fire_job`` still claims
#: the slot first). Run 104: the synchronous ``run_job_now`` path
#: waits the same way now (Run 91 limitation (69) fixed) — its only
#: production caller is the old-double fallback in the agent tool,
#: which already waits 120s for a queued run to settle, so waiting
#: here keeps the two paths consistent instead of one refusing
#: what the other would patiently run.
MANUAL_RUN_WAIT_FOR_IN_FLIGHT_SEC = 120.0

#: How fresh a queued manual run must be to resume after a restart
#: (Run 99). A "run now" request is still "now" within 5 minutes of
#: being queued — a restart inside that window is just a hiccup, and
#: the owner asked for the action to happen, not for a record saying
#: it was interrupted. Older than that, the owner has moved on and a
#: late fire could do the wrong thing at the wrong time (a reminder
#: for "now" at 3am, a macro replayed hours late) — so a stale
#: queued run is interrupted honestly, like before. The window is
#: deliberately short: the dashboard polls a run for 120s and the
#: agent tool waits 120s, so nobody is watching after a few minutes
#: — the resume is for the action, not the watcher. Only rows that
#: never started resume: a run that was already firing when the
#: process died may have partly executed, so it stays interrupted
#: (never re-fired — same rule as OpenClaw's
#: ``markInterruptedStartupRun``).
MANUAL_RUN_RESUME_FRESH_MS = 300_000


class PcCronScheduler:
    def __init__(
        self,
        store: MemoryVectorStore,
        on_trigger: Callable[[Dict[str, Any]], None],
        poll_interval_sec: float = 5.0,
        now_fn: Optional[Callable[[], datetime]] = None,
        on_permanent_failure: Optional[Callable[[Dict[str, Any], Optional[str], int], None]] = None,
        on_event: Optional[Callable[[str, Dict[str, Any]], None]] = None,
        on_manual_run_finished: Optional[Callable[[Dict[str, Any]], None]] = None,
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
        # Called (best-effort) with a copy of the finished run record
        # when a queued manual run settles (Run 91). The app wires this
        # to a data_changed broadcast so every dashboard tab refreshes
        # last-run / enabled state — the same refresh the synchronous
        # POST handler used to send when the run returned.
        self.on_manual_run_finished = on_manual_run_finished
        self._running = False
        self._thread: threading.Thread | None = None
        self._lifecycle_lock = threading.Lock()
        # In-flight jobs (Run 89): the set of job ids whose on_trigger
        # is executing right now — poll fire or manual run. One job
        # must never run twice at once (a macro or reminder action
        # replayed twice), so the poll loop and run_job_now both claim
        # the slot before firing. Run 97: each entry carries an event
        # that is set when the fire finishes, so a queued manual run
        # can wait for the slot instead of failing at once.
        self._in_flight_jobs: Dict[Any, threading.Event] = {}
        self._in_flight_lock = threading.Lock()
        # Already-running skips already recorded (Run 113): job id ->
        # the ``next_run_at`` of the one-shot occurrence whose skip
        # was recorded + emitted. A restored one-shot (Run 112) is
        # re-claimed by every poll while the in-flight fire runs, so
        # without this the same occurrence writes one
        # ``skipped_already_running`` row + one ``cron:job:skipped``
        # event per poll — and ``cron_runs`` keeps only 50 rows per
        # job, so a long macro evicted the job's real history. The
        # poll dict's ``next_run_at`` is the pre-advance value and
        # never changes across re-claims of the same occurrence,
        # while every new occurrence carries a different one, so the
        # key is exact. In-memory only, like the in-flight guard
        # itself: a restart may write one extra row before the map
        # re-learns, which is harmless. Entries are bounded by the
        # number of one-shot jobs that ever skipped — tiny, so no
        # pruning is needed.
        self._already_running_skips: Dict[Any, Any] = {}
        self._already_running_skips_lock = threading.Lock()
        # Queued manual runs (Run 91, OpenClaw enqueueRun / run-queue):
        # enqueue_job_run only admits the run and returns its run id —
        # the actual fire happens on this worker thread, never on the
        # caller's thread, so a long macro no longer blocks the HTTP
        # handler that asked for the run. The worker is a daemon
        # started lazily on the first enqueue; it lives as long as the
        # scheduler object (stop() only stops polling — a queued run
        # must still fire after a poll stop, exactly like run_job_now
        # works while the loop is stopped). Records live in memory for
        # fast get/wait AND durably in the store (Run 92, OpenClaw
        # commitCronRunRequests): a restart no longer drops them —
        # recover_manual_runs() (called by start()) marks whatever
        # was still unfinished as interrupted (Run 99: except a
        # fresh queued run, which resumes on the worker queue
        # instead) and reloads the finished records, so GET
        # /api/cron/runs/<id> keeps working across a restart. _manual_run_events holds one
        # threading.Event per run id so wait_for_manual_run can block
        # without polling.
        self._manual_queue: queue.Queue = queue.Queue()
        self._manual_runs: Dict[str, Dict[str, Any]] = {}
        self._manual_run_events: Dict[str, threading.Event] = {}
        self._manual_runs_lock = threading.Lock()
        self._manual_worker: threading.Thread | None = None
        self._manual_worker_lock = threading.Lock()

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

    def _note_already_running_skip(self, job_id: Any, next_run_at: Any) -> bool:
        """Run 113 — True when this already-running skip is the first
        for this occurrence, False when the same occurrence was
        already skipped (row + event already emitted).

        Only the caller decides what "first" gates: the record and
        the hook event. The claim restore (Run 112) is NOT gated —
        it runs on every poll, because it is what keeps the
        occurrence alive until the in-flight fire finishes. Only
        one-shot jobs are deduped (see the call site): a recurring
        occurrence's next run advances on every claim, so its skips
        are already one per occurrence.
        """
        try:
            with self._already_running_skips_lock:
                if self._already_running_skips.get(job_id) == next_run_at:
                    return False
                self._already_running_skips[job_id] = next_run_at
                return True
        except TypeError:
            # An unhashable next_run_at (never from the real store):
            # fail open — record the skip rather than hide it.
            return True

    def _clear_retry(self, job_id: Any) -> None:
        try:
            clear = getattr(self.store, "clear_retry", None)
            if clear is not None:
                clear(job_id)
        except Exception:
            logger.exception(
                "cron scheduler could not clear retry state (job id=%s)", job_id
            )

    def _retire_if_exhausted(self, job_id: Any) -> None:
        # Run 107 — best-effort like _clear_retry: the store's
        # retire_cron_job_if_exhausted disables the job only when its
        # run budget is spent. An old store double without the method
        # simply keeps the previous behaviour (the next poll's
        # defensive retire still catches it); a store error is logged
        # and the outcome stands — a failed retire must never turn a
        # settled run into a different one. Called at both settle
        # points of a spent job's final occurrence: a successful retry
        # (Run 107) and a final failure (Run 108, limitation (85)).
        try:
            retire = getattr(self.store, "retire_cron_job_if_exhausted", None)
            if retire is not None and retire(job_id):
                logger.info(
                    "cron job retired: run budget spent (job id=%s)",
                    job_id,
                )
        except Exception:
            logger.exception(
                "cron scheduler could not retire spent job (job id=%s)", job_id
            )

    def _restore_claim(self, job_id: Any, next_run_at_ms: Any,
                       expected_next_run_at_ms: Any = None) -> None:
        # Run 109 — best-effort like _retire_if_exhausted: the
        # store's restore_cron_job_claim puts a poll claim back
        # (next_run_at to its pre-advance value, a claimed
        # one-shot re-enabled) after a spend failure refused the
        # fire, so the occurrence is re-claimed by the next poll
        # instead of being lost. An old store double without the
        # method simply keeps the previous behaviour (the
        # occurrence is lost, as before); a restore that fails too
        # leaves the refusal standing — a failed restore must never
        # turn a refused fire into a different outcome. Only an
        # int pre-advance value restores anything: a poll dict
        # without one (an old double) has nothing to put back.
        # Run 111 (Run 109 limitation (86)): the expected value is
        # the poll dict's claimed_next_run_at — the value the claim
        # advanced the job to — so the store only undoes the claim
        # when the row still holds exactly that value; a later owner
        # edit stands instead of being pulled back. An old store
        # double whose restore takes only two arguments gets the
        # two-argument call (the TypeError fallback, same shape as
        # the spend call in _fire_job).
        if not isinstance(next_run_at_ms, int):
            return
        try:
            restore = getattr(self.store, "restore_cron_job_claim", None)
            if restore is not None:
                try:
                    restored = restore(
                        job_id, next_run_at_ms, expected_next_run_at_ms
                    )
                except TypeError:
                    restored = restore(job_id, next_run_at_ms)
                if restored:
                    logger.info(
                        "cron job claim restored: occurrence due again "
                        "(job id=%s)",
                        job_id,
                    )
        except Exception:
            logger.exception(
                "cron scheduler could not restore claim (job id=%s)", job_id
            )

    def _defer_one_shot(self, job_id: Any, deferred_ms: int) -> bool:
        # Run 110 — best-effort like _restore_claim: the store's
        # defer_cron_job re-enables a claimed one-shot at the next
        # window opening, so a one-shot skipped by active hours
        # fires instead of being consumed. An old store double
        # without the method keeps the previous behaviour (the skip
        # is recorded, the job is gone); a deferral that fails too
        # leaves the skip standing — a failed deferral must never
        # turn a recorded skip into a different outcome. Returns
        # True only when the store actually moved the job.
        try:
            defer = getattr(self.store, "defer_cron_job", None)
            if defer is not None and defer(job_id, deferred_ms):
                return True
        except Exception:
            logger.exception(
                "cron scheduler could not defer one-shot job (job id=%s)",
                job_id,
            )
        return False

    def _next_window_open_ms(
        self, window: Any, now_job: datetime, job_tz: Any, job_id: Any
    ) -> Optional[int]:
        # Run 110 — the deferred time for a skipped one-shot, in
        # epoch ms. OpenClaw's earlierUserWindowRetry asks
        # firstCronActiveTimeInRange for the first active minute
        # from now; Elora's window opens once a day, so the next
        # opening is today at the start minute, or tomorrow's
        # (next_window_open). The wall time is converted to epoch
        # in the job's zone (wall_to_epoch_ms): a window that opens
        # inside the spring-forward gap (02:30 on 2026-03-08 in
        # America/New_York) does not exist that day, so the next
        # day's opening is tried instead (at most 3 days — a window
        # that never opens cannot exist, creation refuses it).
        # Never raises: an uncomputable opening keeps the old
        # behaviour (skip recorded, job consumed).
        try:
            tz = resolve_timezone(job_tz)
            when = now_job
            for _ in range(3):
                wall = next_window_open(window[0], when)
                ms = wall_to_epoch_ms(
                    wall.year, wall.month, wall.day,
                    wall.hour, wall.minute, tz,
                )
                if ms is not None:
                    return ms
                when = wall
            return None
        except Exception:
            logger.exception(
                "cron scheduler could not compute next window opening "
                "(job id=%s)",
                job_id,
            )
            return None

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

    # -- manual run (Run 89, OpenClaw ``cron.run``) ------------------

    def _mark_running(self, job_id: Any) -> bool:
        """Claim the in-flight slot for one job id; False if already running."""
        with self._in_flight_lock:
            if job_id in self._in_flight_jobs:
                return False
            self._in_flight_jobs[job_id] = threading.Event()
            return True

    def _unmark_running(self, job_id: Any) -> None:
        with self._in_flight_lock:
            done = self._in_flight_jobs.pop(job_id, None)
        if done is not None:
            # Set outside the lock: a waiter that already holds the
            # event object wakes on this same event, then re-checks
            # the dict (a new fire may have claimed the slot since).
            done.set()

    def _wait_for_job_free(self, job_id: Any, timeout_sec: float) -> bool:
        """Wait until no fire of ``job_id`` is in flight (Run 97).

        Returns True as soon as the slot is free, False when the
        timeout runs out with a fire still in flight. Never raises;
        a garbage timeout means "do not wait at all". The caller
        re-validates the job after this returns — the world may have
        changed while it waited (the owner may have paused or
        deleted the job).
        """
        try:
            timeout = float(timeout_sec)
        except (TypeError, ValueError):
            timeout = 0.0
        deadline = time.monotonic() + max(0.0, timeout)
        while True:
            with self._in_flight_lock:
                done = self._in_flight_jobs.get(job_id)
                if done is None:
                    return True
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            done.wait(remaining)

    def _get_job(self, job_id: int) -> Optional[Dict[str, Any]]:
        """Fetch one job row; None when it does not exist (Run 89).

        Uses the store's ``get_cron_job`` when it has one, and falls
        back to scanning ``list_cron_jobs`` for old store doubles; a
        store with neither fails loudly instead of pretending the job
        is missing.
        """
        getter = getattr(self.store, "get_cron_job", None)
        if getter is not None:
            return getter(job_id)
        lister = getattr(self.store, "list_cron_jobs", None)
        if lister is not None:
            for job in lister(include_disabled=True):
                if job.get("id") == job_id:
                    return job
            return None
        raise AttributeError("store has no get_cron_job")

    def _fire_job(self, job: Dict[str, Any], manual: bool = False) -> Dict[str, Any]:
        """Fire one job through ``on_trigger``; the poll loop and a manual
        run share this path (Run 89).

        Returns OpenClaw's run-result shape — ``{"ok", "ran", "reason",
        "jobId"}``: ``ran`` says the trigger executed, ``ok`` says it
        returned without raising. A trigger that returns and then fails
        (a macro that errored, a Mercury submission that was refused)
        still reports ``ok: True`` here — whether the action itself
        succeeded is the ``cron:job:completed`` event's ``ok`` (Run 87),
        exactly like a scheduled fire. Success recording stays with
        ``on_trigger`` (app.py records the real outcome); only
        failures are recorded here, because ``on_trigger`` never gets
        to record them.
        """
        job_id = job.get("id")
        if not self._mark_running(job_id):
            # The same job is already firing — a manual run racing a
            # poll fire, or the reverse. Never run one job twice at
            # once (a macro or reminder action replayed twice). Both
            # manual paths wait for the slot first (Run 97 for the
            # queued worker, Run 104 for the synchronous
            # ``run_job_now``), so a manual run only lands here when
            # the in-flight fire outlasted that wait. The manual
            # caller gets the refusal directly; a poll occurrence
            # that loses the race is a skip, visible to hooks (Run 85
            # rule: every skip is visible — once per occurrence since
            # Run 113; repeats of the same restored one-shot are not
            # re-emitted) — and a one-shot occurrence is recorded,
            # because the poll already consumed it and it would
            # otherwise vanish without a trace. The losing occurrence
            # spends no run of the budget (Run 106): the spend
            # happens below, after this claim, so only the fire that
            # actually runs is counted.
            is_once = str(job.get("schedule_type")) == "once"
            if manual:
                # A manual run only lands here when the in-flight
                # fire outlasted its wait (Runs 97/104) — the caller
                # gets the refusal directly, nothing is recorded.
                logger.info(
                    "cron job skipped: already running (job id=%s title=%r)",
                    job_id,
                    job.get("title"),
                )
            else:
                # Run 113 — dedupe: a restored one-shot (Run 112) is
                # re-claimed by every poll while the in-flight fire
                # runs, so the same occurrence would otherwise write
                # one skip row + one skip event per poll. The first
                # skip is recorded + emitted exactly as before; a
                # repeat of the same occurrence is only a debug line.
                # Recurring skips are never deduped (their next run
                # advances on every claim, so each skip is already a
                # different occurrence) — ``first_skip`` stays True
                # for them and their behaviour is unchanged.
                first_skip = True
                if is_once:
                    first_skip = self._note_already_running_skip(
                        job_id, job.get("next_run_at")
                    )
                if first_skip:
                    logger.info(
                        "cron job skipped: already running (job id=%s title=%r)",
                        job_id,
                        job.get("title"),
                    )
                else:
                    logger.debug(
                        "cron job still skipped: already running "
                        "(job id=%s title=%r); same occurrence, skip "
                        "not recorded again",
                        job_id,
                        job.get("title"),
                    )
                if is_once:
                    if first_skip:
                        self._record_run(job_id, SKIPPED_ALREADY_RUNNING)
                    if not job.get("is_retry"):
                        # Run 112 — OpenClaw has no such shape: its
                        # claim, budget check and charge share one
                        # transaction (``src/cron/store/run-queue.
                        # worker.ts`` — "The guard, receipt activation,
                        # and monotonic charge share this transaction.
                        # Recovery never refunds a launch whose
                        # execution outcome may be unknown."), so a
                        # launch that never starts leaves no claim to
                        # put back. Elora's poll claim already
                        # disabled this one-shot before the race was
                        # lost, so without this the occurrence vanished
                        # (Run 80 limitation (81)'s sibling — Run 105
                        # limitation (89)): the skip is recorded and
                        # the budget unspent, but the job never fired.
                        # Put the claim back — the same
                        # ``_restore_claim`` the spend-failure path
                        # uses (Run 109, compare-and-swap since Run
                        # 111) — so the next poll re-claims the same
                        # occurrence and fires it once the in-flight
                        # fire finishes. The in-flight fire is always
                        # a different occurrence (a manual run, or a
                        # retry): the poll claim is the only way this
                        # occurrence could be handed out, so restoring
                        # it can never double-fire the same occurrence.
                        # A skipped retry is NOT restored: it is the
                        # same failed occurrence's re-attempt, and
                        # restoring it would fight the retry ladder
                        # (Run 81) — the Run 110 deferral makes the
                        # same deliberate choice for active-hours
                        # skips, and the retry keeps the old behaviour
                        # (skip recorded, job stays disabled).
                        self._restore_claim(
                            job_id, job.get("next_run_at"),
                            job.get("claimed_next_run_at"),
                        )
                if first_skip:
                    self._emit_event(
                        CRON_JOB_SKIPPED,
                        self._job_payload(job, reason=SKIP_REASON_ALREADY_RUNNING),
                    )
            return {"ok": True, "ran": False, "reason": "already-running", "jobId": job_id}
        try:
            if manual:
                # A manual run is an extra occurrence, not the scheduled
                # one: consume a one-shot before firing (poll_due_jobs
                # does the same when it hands a job to the loop), so a
                # crash mid-trigger cannot leave it enabled to fire
                # again. This runs outside the trigger's try below on
                # purpose: a store that cannot consume is a broken
                # store, not a failed trigger — it raises loudly
                # instead of recording a fake "failed" run for a job
                # that never fired. The store method is fetched the
                # same getattr way as schedule_retry / clear_retry.
                consume = getattr(self.store, "mark_cron_job_fired", None)
                if consume is None:
                    raise AttributeError("store has no mark_cron_job_fired")
                spent = consume(job_id)
                if spent == "exhausted":
                    # Run 107 (OpenClaw launch gate): the job's budget
                    # is already spent — a final retry is still pending
                    # for it (schedule_retry re-enabled it), or a
                    # scheduled fire just spent the last run. A forced
                    # run on a spent job is refused, never a (max+1)-th
                    # run; the pending retry can still fire (it spends
                    # nothing — same occurrence). The spend is the
                    # commit point, so nothing was incremented. A
                    # False spend (job gone between re-read and fire)
                    # is still ignored here, as before — the pre-
                    # existing delete race (Run 89 limitation (59)).
                    logger.info(
                        "cron manual run refused: run budget spent "
                        "(job id=%s title=%r)",
                        job_id,
                        job.get("title"),
                    )
                    return {
                        "ok": True,
                        "ran": False,
                        "reason": "budget-exhausted",
                        "jobId": job_id,
                    }
                job = dict(job)
                job["manual_run"] = True
            elif not job.get("is_retry"):
                # Run 106 (OpenClaw cron maxRuns, Run 105 limitation
                # (80)): a scheduled fire spends one run of the budget
                # HERE, at fire time — after the active-hours gate (the
                # loop) and after the in-flight claim above — so an
                # occurrence the gate skipped, or one that lost the
                # already-running race, never spends a run. OpenClaw
                # counts the same way: its counter increments at launch
                # (run-queue.worker.ts), and a job filtered out before
                # launch never reaches the counter. A retry spends
                # nothing: it is the same occurrence's re-attempt,
                # already counted when it first fired. The store method
                # is the same atomic increment + retire the manual path
                # uses; the poll dict's next_run_at is the pre-advance
                # value, so a retiring spend puts it back instead of
                # leaving a future next run on a dead job (Run 105's
                # display invariant — the card always shows it).
                spend = getattr(self.store, "mark_cron_job_fired", None)
                if spend is not None:
                    restore = job.get("next_run_at")
                    try:
                        if isinstance(restore, int):
                            try:
                                spent = spend(
                                    job_id, next_run_at_ms=restore
                                )
                            except TypeError:
                                # An old store double without the
                                # keyword — spend without the restore.
                                spent = spend(job_id)
                        else:
                            spent = spend(job_id)
                    except Exception:
                        logger.exception(
                            "cron job budget spend failed (job id=%s); "
                            "not firing",
                            job_id,
                        )
                        # Run 109 (Run 105 limitation (84)): the poll
                        # already advanced next_run_at, so a refused
                        # fire would strand the occurrence — it would
                        # never be claimed again, even though the
                        # budget is intact. Put the claim back, so
                        # the next poll re-claims the same occurrence
                        # and fires it once the store works again.
                        # Best-effort (see _restore_claim): a store
                        # that cannot restore either leaves the
                        # occurrence lost, exactly as before — the
                        # refusal itself never changes. Run 111: the
                        # poll dict's claimed_next_run_at is passed
                        # through, so the restore is a compare-and-
                        # swap on the claim's own write and a later
                        # owner edit is never pulled back.
                        self._restore_claim(
                            job_id, restore, job.get("claimed_next_run_at")
                        )
                        return {
                            "ok": False,
                            "ran": False,
                            "reason": "budget-spend-failed",
                            "jobId": job_id,
                        }
                    if spent is False:
                        # The job vanished between the poll and the
                        # fire (deleted from the dashboard) — the
                        # spend is the commit point, so a refused
                        # spend means the fire is refused too, instead
                        # of running an action the owner just
                        # cancelled. A double that returns None (no
                        # answer) still fires, as before.
                        logger.info(
                            "cron job not fired: job is gone "
                            "(job id=%s)",
                            job_id,
                        )
                        return {
                            "ok": False,
                            "ran": False,
                            "reason": "not_found",
                            "jobId": job_id,
                        }
                    if spent == "exhausted":
                        # Run 107 (OpenClaw launch gate): a manual run
                        # spent the last run of the budget after the
                        # poll claimed this occurrence, so the spend
                        # refused atomically — this occurrence never
                        # runs as a (max+1)-th. The skip is visible to
                        # hooks, like the already-running race above;
                        # the manual run that spent the budget is the
                        # one recorded, not this occurrence.
                        logger.info(
                            "cron job skipped: run budget spent "
                            "(job id=%s title=%r)",
                            job_id,
                            job.get("title"),
                        )
                        self._emit_event(
                            CRON_JOB_SKIPPED,
                            self._job_payload(
                                job, reason=SKIP_REASON_BUDGET_EXHAUSTED
                            ),
                        )
                        return {
                            "ok": True,
                            "ran": False,
                            "reason": "budget-exhausted",
                            "jobId": job_id,
                        }
                else:
                    # An old store double (pre-Run-105) cannot count
                    # runs at all — fire uncounted rather than refuse
                    # a job that used to run (Run 81's getattr-guard
                    # precedent for the retry methods).
                    logger.warning(
                        "cron job budget spend unavailable (job id=%s); "
                        "firing without spending a run",
                        job_id,
                    )
            elif job.get("is_retry"):
                # Run 114 — a retry spends nothing (it is the same
                # occurrence's re-attempt), but it IS a real run, so
                # it stamps last_run_at here, at the same point a
                # fresh fire spends — before the trigger runs, so a
                # trigger that then fails still counts as a run,
                # exactly like a fresh fire. Best-effort: the stamp
                # is a display value, not the commit point, so a
                # store that cannot stamp (old double, broken store)
                # never refuses the fire.
                stamp = getattr(self.store, "stamp_cron_job_last_run", None)
                if stamp is not None:
                    try:
                        stamp(job_id)
                    except Exception:
                        logger.warning(
                            "cron job last-run stamp failed (job id=%s)",
                            job_id,
                        )
            try:
                if not manual and winsound is not None:
                    try:
                        winsound.MessageBeep(winsound.MB_ICONEXCLAMATION)
                    except Exception:
                        pass
                self.on_trigger(job)
            except Exception as exc:
                # One crashing job must not kill the rest of the batch
                # (poll) or hide behind a 200 (manual run). Run 81: a
                # failed occurrence is no longer lost — a transient failure
                # queues a bounded retry, a permanent one (or an exhausted
                # budget) is recorded + alerted.
                hint = self._handle_trigger_failure(job, exc)
                return {
                    "ok": False,
                    "ran": True,
                    "reason": hint.get("category") or "failed",
                    "jobId": job_id,
                }
            else:
                # The trigger ran: a hook watching cron jobs now sees the
                # fire (Run 85) — tagged manual so a hook can tell a
                # test-fire from a scheduled one. Success recording itself
                # stays with on_trigger (app.py records the real outcome).
                extra = {"manual": True} if manual else {}
                self._emit_event(
                    CRON_JOB_TRIGGERED, self._job_payload(job, **extra)
                )
                if manual or job.get("is_retry"):
                    # A manual run that lands while a retry is pending makes
                    # that retry moot (the action just ran); the poll path
                    # clears only its own retries, as before.
                    self._clear_retry(job_id)
                if job.get("is_retry"):
                    # Run 107 — retire a spent job the moment its final
                    # retry succeeds (Run 105 limitation (83)): the
                    # retry spent nothing, so without this the job
                    # would sit enabled with run_count == max_runs
                    # until the next poll retired it — and a manual run
                    # in that window could spend a (max+1)-th run.
                    # OpenClaw retires in the launch transaction
                    # itself; Elora retires here, at the settle point,
                    # which is the earliest moment the outcome is
                    # known. A job whose budget was raised while the
                    # retry was pending is not exhausted and stays
                    # enabled, as it should.
                    self._retire_if_exhausted(job_id)
                return {"ok": True, "ran": True, "jobId": job_id}
        finally:
            self._unmark_running(job_id)

    def run_job_now(self, job_id: Any) -> Dict[str, Any]:
        """Run one job now, on demand (Run 89, OpenClaw ``cron.run``).

        OpenClaw's ``cron.run(job.id, "force")`` fires a job outside
        its schedule: a disabled job is refused (``ran: False, reason:
        "disabled"``), a job already running is refused (``"already-
        running"``), anything else runs through the same trigger path
        as a scheduled fire — same ``on_trigger``, same retry /
        final-failure handling, same ``cron:job:triggered`` event
        (tagged ``manual: true``) and the same outcome record +
        ``cron:job:completed`` from the app. Differences from a
        scheduled fire, all deliberate: the active-hours window is
        bypassed (the owner asked for *now* — OpenClaw's "force"
        mode), the job's ``next_run_at`` is untouched (a manual run is
        an extra occurrence), a one-shot job is consumed by firing it
        (OpenClaw disables a one-shot after it runs), and there is no
        Windows beep (the owner is sitting at the dashboard that asked
        for the run). Works even while the poll loop is stopped — the
        run does not go through the poll at all. A missing job is
        ``{"ok": False, "ran": False, "reason": "not_found"}``.

        Run 104 — wait-and-retry (Run 91 limitation (69) fixed):
        OpenClaw only waits and retries on its on-exit path
        (``runOnExit`` waits for the active run with
        ``waitForCronJobRun``, then tries once more); Elora's queued
        worker already does the same for every queued run (Run 97),
        and this path now does it too. A job already firing no
        longer means an instant ``"already-running"`` refusal: the
        call waits up to ``MANUAL_RUN_WAIT_FOR_IN_FLIGHT_SEC`` for
        the slot, then re-reads the job (a pause, delete, or a
        one-shot the poll just consumed is honoured — the run is
        refused instead of firing the same occurrence twice) and
        fires. A fire that outlasts the wait still ends honestly
        as ``"already-running"`` — the wait only removes the race.
        """
        try:
            jid = int(job_id)
        except (TypeError, ValueError):
            return {"ok": False, "ran": False, "reason": "not_found", "jobId": job_id}
        job = self._get_job(jid)
        if job is None:
            return {"ok": False, "ran": False, "reason": "not_found", "jobId": jid}
        if not job.get("enabled"):
            logger.info(
                "cron manual run refused: job is disabled (job id=%s title=%r)",
                jid,
                job.get("title"),
            )
            return {"ok": True, "ran": False, "reason": "disabled", "jobId": jid}
        # The poll may be firing this job right now — wait for the
        # slot (Run 97's wait, same bound as the queued worker),
        # then re-read: the owner may have paused or deleted the job
        # while waiting, and a one-shot the poll just fired is
        # already consumed (disabled) by then, so re-firing it here
        # would run the same occurrence twice.
        self._wait_for_job_free(jid, MANUAL_RUN_WAIT_FOR_IN_FLIGHT_SEC)
        job = self._get_job(jid)
        if job is None:
            return {"ok": False, "ran": False, "reason": "not_found", "jobId": jid}
        if not job.get("enabled"):
            logger.info(
                "cron manual run refused: job was disabled while waiting "
                "for an in-flight fire (job id=%s title=%r)",
                jid,
                job.get("title"),
            )
            return {"ok": True, "ran": False, "reason": "disabled", "jobId": jid}
        return self._fire_job(job, manual=True)

    # -- queued manual run (Run 91, OpenClaw enqueueRun / run-queue) --

    def _manual_queue_state_locked(self, job_id: int, run_id: Optional[str] = None) -> Dict[str, Any]:
        """Live queue state for one job's manual runs (lock held).

        Run 94 — queue position (Run 93 limitation (70)): OpenClaw
        exposes no queue position at all — its ``enqueueRun`` returns
        only ``{ok, enqueued, runId}`` and its ``queuedManualRuns``
        is an unordered ``Map<runId, Promise>`` — so the dashboard
        could never say where a queued run stands. Elora can: the
        records dict keeps admission order, so a queued run's
        position is its index among the same job's queued records.
        ``queuePosition`` is 1-based among the waiting runs;
        ``runsAhead`` counts the runs that must fire before this one
        (the firing run, if any, plus the queued runs ahead of it);
        ``queuedCount`` is how many runs of the job are waiting in
        total. All three are live-only — a settled record has no
        position, so callers must read them only while the run is
        queued (``get_manual_run`` attaches them at read time, never
        stored, so a persisted snapshot can never go stale).
        """
        running_run_id = None
        queued_run_ids = []
        for rid, record in self._manual_runs.items():
            if record.get("jobId") != job_id:
                continue
            if record.get("status") == "running":
                running_run_id = rid
            elif record.get("status") == "queued":
                queued_run_ids.append(rid)
        queue_position = None
        runs_ahead = 0
        if run_id is not None and run_id in queued_run_ids:
            queue_position = queued_run_ids.index(run_id) + 1
            runs_ahead = (1 if running_run_id is not None else 0) + (queue_position - 1)
        return {
            "runningRunId": running_run_id,
            "queuedRunIds": queued_run_ids,
            "queuePosition": queue_position,
            "runsAhead": runs_ahead,
            "queuedCount": len(queued_run_ids),
        }

    def get_job_manual_queue(self, job_id: Any) -> Optional[Dict[str, Any]]:
        """Live queue state for one job's manual runs (Run 94).

        ``{"jobId", "runningRunId", "queued": [{runId,
        queuePosition, runsAhead, createdAtMs}]}`` — the queued list
        is in firing order, so the dashboard (or an agent tool) can
        show how many runs wait for a job without knowing any run
        id. A missing job is None; a job with nothing waiting
        returns an empty ``queued`` list.
        """
        try:
            jid = int(job_id)
        except (TypeError, ValueError):
            return None
        if self._get_job(jid) is None:
            return None
        with self._manual_runs_lock:
            state = self._manual_queue_state_locked(jid)
            queued = []
            for index, rid in enumerate(state["queuedRunIds"]):
                record = self._manual_runs[rid]
                queued.append(
                    {
                        "runId": rid,
                        "queuePosition": index + 1,
                        "runsAhead": (1 if state["runningRunId"] is not None else 0) + index,
                        "createdAtMs": record.get("createdAtMs"),
                    }
                )
            return {"jobId": jid, "runningRunId": state["runningRunId"], "queued": queued}

    def get_all_manual_queues(self) -> Dict[int, Dict[str, Any]]:
        """Live queue state for every job with a firing or waiting manual run.

        Run 96 (extended Run 98): ``{jobId: {"jobId", "runningRunId",
        "queued": [{runId, queuePosition, runsAhead, createdAtMs}]}}`` —
        the same shape ``get_job_manual_queue`` returns for one job, for
        all jobs at once, so the dashboard's queue badges need one GET
        instead of one per job per sweep (Run 95 limitation (73)). A
        firing-only job appears too, with ``runningRunId`` set and
        ``queued`` empty — its card badge says "Running…" (Run 98, Run
        95 limitation (74)); before Run 98 only jobs with at least one
        waiting run appeared, so a run the agent tool enqueued was
        invisible while it fired. A job that left the list (deleted)
        never appears. Like the per-job read this is live-only —
        positions are computed from the in-memory records at read time,
        never stored. One lock hold snapshots the active records; the
        store lookups for still-existing jobs happen outside it.
        """
        with self._manual_runs_lock:
            snapshot = [
                (rid, dict(record))
                for rid, record in self._manual_runs.items()
                if record.get("status") in ("running", "queued")
            ]
        by_job: Dict[int, list] = {}
        for rid, record in snapshot:
            try:
                jid = int(record.get("jobId"))
            except (TypeError, ValueError):
                continue
            by_job.setdefault(jid, []).append((rid, record))
        out: Dict[int, Dict[str, Any]] = {}
        for jid, entries in by_job.items():
            if self._get_job(jid) is None:
                continue
            running_run_id = None
            for rid, record in entries:
                if record.get("status") == "running":
                    running_run_id = rid
                    break
            queued = []
            for index, (rid, record) in enumerate(
                [(r, rec) for r, rec in entries if rec.get("status") == "queued"]
            ):
                queued.append(
                    {
                        "runId": rid,
                        "queuePosition": index + 1,
                        "runsAhead": (1 if running_run_id is not None else 0) + index,
                        "createdAtMs": record.get("createdAtMs"),
                    }
                )
            # Run 98 — no "waiting only" gate: a firing-only job
            # appears with runningRunId set and queued [], so its card
            # badge can say "Running…" (Run 95 limitation (74)). A
            # job with nothing firing or waiting never reaches here —
            # the snapshot above only holds running/queued records.
            out[jid] = {"jobId": jid, "runningRunId": running_run_id, "queued": queued}
        return out

    def _prune_manual_runs_locked(self) -> None:
        """Drop the oldest finished records past the cap (lock held).

        Only finished records are pruned — a queued or running record
        is a run that has not fired yet, and losing it would silently
        drop the owner's request.
        """
        while len(self._manual_runs) > MAX_MANUAL_RUN_RECORDS:
            oldest_done = None
            for run_id, record in self._manual_runs.items():
                if record["status"] != "done":
                    continue
                if oldest_done is None or record["createdAtMs"] < self._manual_runs[oldest_done]["createdAtMs"]:
                    oldest_done = run_id
            if oldest_done is None:
                return
            del self._manual_runs[oldest_done]
            self._manual_run_events.pop(oldest_done, None)

    # -- durable manual-run records (Run 92, OpenClaw
    # commitCronRunRequests) ------------------------------------------
    # Every status change is written to the store as well as to the
    # in-memory cache, best-effort: a store that cannot persist (an
    # old double without the new methods, a locked DB) must never
    # break the run itself — the in-memory record still fires and
    # settles, exactly like Run 91. All three helpers swallow their
    # own exceptions and log, so callers never need try/except.

    def _persist_manual_run(self, record: Dict[str, Any]) -> None:
        """Durably admit one queued run (best-effort, never raises)."""
        try:
            save = getattr(self.store, "save_manual_run", None)
            if save is not None:
                save(record["runId"], record["jobId"], record["createdAtMs"])
        except Exception:
            logger.exception(
                "cron manual run could not be persisted (run id=%s); continuing in-memory",
                record.get("runId"),
            )

    def _persist_manual_run_update(
        self,
        run_id: str,
        status: str,
        result: Optional[Dict[str, Any]] = None,
        finished_at_ms: Optional[int] = None,
    ) -> None:
        """Durably record one run's status change (best-effort)."""
        try:
            update = getattr(self.store, "update_manual_run", None)
            if update is not None:
                update(run_id, status, result=result, finished_at_ms=finished_at_ms)
        except Exception:
            logger.exception(
                "cron manual run update could not be persisted (run id=%s); continuing in-memory",
                run_id,
            )

    def _prune_persisted_manual_runs(self) -> None:
        """Prune durable finished records to the same cap (best-effort)."""
        try:
            prune = getattr(self.store, "prune_manual_runs", None)
            if prune is not None:
                prune(MAX_MANUAL_RUN_RECORDS)
        except Exception:
            logger.exception("cron manual run prune could not be persisted; continuing")

    def recover_manual_runs(self) -> Dict[str, Any]:
        """Recover durable manual-run records after a restart (Run 92).

        Boot-time step, called by :meth:`start`: whatever was still
        queued/running when the process died is marked interrupted
        (it never fired and never will — the owner gets an honest
        record instead of a vanished run), and the finished records
        are reloaded into the in-memory cache so get/wait keep working
        across the restart. Runs live in *this* process are excluded
        from the interruption — a recovery called while the worker is
        running must never mark a live run from under it. Safe to
        call twice: the second call finds nothing unfinished and
        loads nothing new. An old store double without the new
        methods degrades to ``{"ok": True, "interrupted": 0,
        "loaded": 0, "resumed": 0}`` — Run 91 behaviour, no crash.

        Run 99 — resume (OpenClaw run-recovery model: receipts keep
        their occurrence across a restart and startup owns recovery —
        ``src/cron/store/run-queue.worker.ts`` "keep their occurrence
        across a restart" + ``run-recovery.kernel.ts``): a queued run
        that never started and is still fresh (queued within
        ``MANUAL_RUN_RESUME_FRESH_MS``) is put back on the worker
        queue instead of being interrupted — the restart was a
        hiccup, the owner still wants the action. The worker
        re-validates the job at fire time (Run 97), so a job paused
        or deleted during the downtime settles honestly as
        ``disabled`` / ``not_found`` instead of firing. A run that
        was already firing stays interrupted (it may have partly
        executed — re-firing could replay a macro), and a stale
        queued run stays interrupted too (a "run now" from hours ago
        firing late is the wrong action at the wrong time).
        Resumed runs keep their original ``createdAtMs`` and queue
        order, so the queue summary and the dashboard badge show
        them again (Run 98 limitation (71) class) instead of going
        blank after a restart.
        """
        interrupted = 0
        loaded = 0
        resumed = 0
        with self._manual_runs_lock:
            live_ids = set(self._manual_runs)
        # Run 99: which unfinished rows are fresh enough to resume?
        # Decided BEFORE the marker runs, from the durable list — a
        # store without list_unfinished_manual_runs (old double)
        # simply resumes nothing, and the old interrupt-everything
        # behaviour below still applies.
        resume_rows: list = []
        try:
            lister = getattr(self.store, "list_unfinished_manual_runs", None)
            if lister is not None:
                now_ms = int(time.time() * 1000)
                for row in lister() or []:
                    if row.get("status") != "queued":
                        continue
                    if row.get("runId") in live_ids:
                        continue
                    # A row without an id, a job, or a timestamp
                    # cannot be resumed safely (a hand-built double
                    # row) — it is interrupted below, like before.
                    if not isinstance(row.get("runId"), str):
                        continue
                    if row.get("jobId") is None:
                        continue
                    created = row.get("createdAtMs")
                    if not isinstance(created, (int, float)):
                        continue
                    if now_ms - int(created) > MANUAL_RUN_RESUME_FRESH_MS:
                        continue
                    resume_rows.append(dict(row))
        except Exception:
            logger.exception("cron manual-run recovery could not list unfinished runs")
            resume_rows = []
        resume_ids = {row["runId"] for row in resume_rows}
        try:
            marker = getattr(self.store, "mark_interrupted_manual_runs", None)
            if marker is not None:
                interrupted = marker(exclude_run_ids=live_ids | resume_ids) or 0
        except Exception:
            logger.exception("cron manual-run recovery could not mark interrupted runs")
        try:
            lister = getattr(self.store, "list_manual_runs", None)
            if lister is not None:
                for row in lister(MAX_MANUAL_RUN_RECORDS) or []:
                    # Only settled rows reload: after marking, no
                    # queued/running row should remain — if one does
                    # (the marker failed), it stays unknown rather
                    # than becoming a wait that can never settle.
                    if row.get("status") not in ("done", "interrupted"):
                        continue
                    with self._manual_runs_lock:
                        if row["runId"] in self._manual_runs:
                            continue
                        self._manual_runs[row["runId"]] = dict(row)
                        # Settled rows only (guard above), so the event
                        # is set: wait returns their stored result.
                        event = threading.Event()
                        event.set()
                        self._manual_run_events[row["runId"]] = event
                    loaded += 1
        except Exception:
            logger.exception("cron manual-run recovery could not reload finished runs")
        # Run 99: put the fresh queued runs back on the worker queue.
        # Their DB rows stay 'queued' (the marker excluded them), the
        # in-memory records are queued again with the original
        # createdAtMs, and the worker fires them — re-validating the
        # job first, exactly like a run that was never interrupted.
        # The record goes in BEFORE the queue put: the worker looks
        # the record up first thing, and a put without a record
        # would make it silently drop the run. Only rows this call
        # inserted are put — a concurrent recovery inserting the same
        # row first must never cause a double put (double fire).
        inserted: list = []
        if resume_rows:
            with self._manual_runs_lock:
                for row in resume_rows:
                    if row["runId"] in self._manual_runs:
                        continue
                    self._manual_runs[row["runId"]] = {
                        "runId": row["runId"],
                        "jobId": row["jobId"],
                        "status": "queued",
                        "result": None,
                        "createdAtMs": row["createdAtMs"],
                        "finishedAtMs": None,
                    }
                    self._manual_run_events[row["runId"]] = threading.Event()
                    inserted.append(row)
            # Queue puts happen outside the lock, in created_at order
            # (list_unfinished_manual_runs orders ASC) so positions
            # are the same as before the restart.
            for row in inserted:
                self._manual_queue.put((row["runId"], row["jobId"]))
            resumed = len(inserted)
            if resumed:
                self._ensure_manual_worker()
                logger.info(
                    "cron manual-run recovery resumed %d queued run(s) after restart",
                    resumed,
                )
        return {"ok": True, "interrupted": interrupted, "loaded": loaded, "resumed": resumed}

    def _ensure_manual_worker(self) -> None:
        """Start the manual-run worker thread if it is not alive."""
        with self._manual_worker_lock:
            if self._manual_worker is not None and self._manual_worker.is_alive():
                return
            self._manual_worker = threading.Thread(
                target=self._manual_run_worker, daemon=True, name="RosePcCronManualRun"
            )
            self._manual_worker.start()

    def _manual_run_worker(self) -> None:
        """Drain the manual-run queue serially, one job at a time.

        Serial on purpose: the queue is the one place where two
        manual runs of *different* jobs could otherwise overlap and
        both hold the dashboard's attention at once, and it is also
        what serializes repeats of the *same* job — a second manual
        run of a firing job queues behind it (Run 93) instead of
        being refused, and this worker is what fires it when the
        first one finishes. A bug in one run's handling must never
        kill the worker, so every item is wrapped — the run is
        recorded as failed and the queue keeps draining.
        """
        while True:
            run_id, job_id = self._manual_queue.get()
            try:
                self._process_manual_run(run_id, job_id)
            except Exception:
                logger.exception(
                    "cron manual run worker failed (run id=%s job id=%s); continuing",
                    run_id,
                    job_id,
                )
                self._finish_manual_run(
                    run_id,
                    {"ok": False, "ran": False, "reason": "failed", "jobId": job_id},
                )
            finally:
                self._manual_queue.task_done()

    def _finish_manual_run(self, run_id: str, result: Dict[str, Any]) -> None:
        """Mark one queued run done and wake its waiters (never raises).

        Run 102 — durable-first (limitation (76)): the "done" status
        becomes visible in memory only AFTER the durable row says
        "done" and the durable cap prune has run. Before this run
        the in-memory record flipped to "done" first and the store
        update followed, so a poller reading ``get_manual_run`` could
        see "done" while the store still said "running" — and a
        crash in that window left recovery marking the run
        interrupted even though the dashboard had already shown it
        done. Now the order is: persist the settled row, prune the
        durable cap, then flip the in-memory record (and prune the
        in-memory cap in the same lock hold, so memory and store
        stay in step as Run 92 intended), then set the event. A
        poller can therefore only ever see "running" while the store
        is settling — stale but never ahead of the truth — and an
        event waiter always wakes to a settled + persisted record.

        The finish callback fires outside the records lock, best-
        effort — a throwing callback must not lose the record or
        leave a waiter blocked: the event is set before the callback
        runs, so waiters always see the finished record. The event
        reference is captured under the lock before the in-memory
        prune, so even a run pruned at its own finish (it was the
        oldest finished record by created time) still wakes its
        waiter — the waiter then reads the settled row back from the
        store fallback.
        """
        with self._manual_runs_lock:
            record = self._manual_runs.get(run_id)
            if record is None:
                return
            event = self._manual_run_events.get(run_id)
        finished_at_ms = int(time.time() * 1000)
        result_copy = dict(result)
        # Durable first, then visible: a waiter or poller that reads
        # through the store fallback sees the settled row either way.
        # The store row carries the same finished timestamp as the
        # in-memory record, so the two never disagree by a millisecond.
        self._persist_manual_run_update(
            run_id, "done", result=result_copy, finished_at_ms=finished_at_ms
        )
        self._prune_persisted_manual_runs()
        with self._manual_runs_lock:
            record = self._manual_runs.get(run_id)
            if record is not None:
                record["status"] = "done"
                record["result"] = dict(result_copy)
                record["finishedAtMs"] = finished_at_ms
                self._prune_manual_runs_locked()
                # Keep the pre-prune event: this record may itself
                # have been the oldest finished one and just pruned.
                event = self._manual_run_events.get(run_id) or event
        if event is not None:
            event.set()
        if self.on_manual_run_finished is not None and record is not None:
            try:
                self.on_manual_run_finished(dict(record))
            except Exception:
                logger.exception(
                    "cron manual-run-finished callback failed (run id=%s)", run_id
                )

    def _validate_manual_run_job(
        self, run_id: str, job_id: Any
    ) -> Optional[Dict[str, Any]]:
        """Re-read the job for a queued manual run (Run 97 helper).

        Returns the job dict when it can fire, else finishes the run
        (``not_found`` for a deleted job, ``disabled`` for a paused
        one) and returns None. Both call sites share it: the first
        validation catches a pause/delete that happened while the run
        waited in the queue, the second catches one that happened
        while the run waited for an in-flight fire to finish — a
        one-shot the poll just consumed is already disabled by then,
        so the manual run is honestly refused instead of firing the
        same occurrence twice.
        """
        job = self._get_job(job_id)
        if job is None:
            self._finish_manual_run(
                run_id, {"ok": False, "ran": False, "reason": "not_found", "jobId": job_id}
            )
            return None
        if not job.get("enabled"):
            logger.info(
                "cron queued manual run refused: job was disabled after enqueue "
                "(run id=%s job id=%s title=%r)",
                run_id,
                job_id,
                job.get("title"),
            )
            self._finish_manual_run(
                run_id, {"ok": True, "ran": False, "reason": "disabled", "jobId": job_id}
            )
            return None
        return job

    def _process_manual_run(self, run_id: str, job_id: Any) -> None:
        """Fire one queued manual run; the job is re-read at fire time.

        The run was admitted minutes ago — the owner may have paused
        or deleted the job since. OpenClaw re-validates at activation
        too (its run-queue commit), so Elora does the same: a job that
        is gone reports ``not_found``, a paused one ``disabled``, and
        neither ever reaches on_trigger. A job deleted between this
        re-read and the fire is the pre-existing delete race (Run 89
        limitation (59)) — the fire still runs once, exactly like a
        poll fire in the same window.

        Run 97: a poll fire may have claimed this job a moment ago —
        the scheduled occurrence firing while the owner (or the
        agent) asked for a manual run. OpenClaw only waits and
        retries on its on-exit path (``runOnExit`` waits for the
        active run, then tries once more); Elora's worker waits for
        every queued run (bounded by
        ``MANUAL_RUN_WAIT_FOR_IN_FLIGHT_SEC``), then re-validates
        and fires. A fire that outlasts the wait still ends as
        already-running, honestly — the wait only removes the race.

        Run 103 — durable-first "running" (Run 102 limitation (79)):
        the run stays "queued" while it is validated and waits for
        an in-flight fire — it has not started firing yet, so
        neither the durable row nor the visible record may call it
        "running" before then. Only once both validations pass and
        the slot is free does the store row move to "running", and
        only then does the in-memory record flip, immediately
        before ``_fire_job``. A crash can therefore never leave a
        fresh durable "queued" row behind for a run that already
        fired (recovery would resume + re-fire it, Run 99) — and a
        run refused by validation never gets a durable "running"
        row at all: its store row goes "queued" straight to "done",
        exactly like a run that was never claimed.
        """
        with self._manual_runs_lock:
            record = self._manual_runs.get(run_id)
            if record is None:
                return
        job = self._validate_manual_run_job(run_id, job_id)
        if job is None:
            return
        # The poll may be firing this job right now — wait for the
        # slot, then re-validate: the owner may have paused or
        # deleted the job while waiting.
        self._wait_for_job_free(job_id, MANUAL_RUN_WAIT_FOR_IN_FLIGHT_SEC)
        job = self._validate_manual_run_job(run_id, job_id)
        if job is None:
            return
        # Durable first, then visible (Run 102 order for "done", now
        # for "running" too): the store must say "running" before
        # _fire_job can execute any effect. A crash between the two
        # steps leaves a durable "running" row for a run that never
        # fired — recovery marks it interrupted instead of resuming
        # it, which is the safe side (no double fire), and the
        # window is the single persist call itself.
        self._persist_manual_run_update(run_id, "running")
        with self._manual_runs_lock:
            record = self._manual_runs.get(run_id)
            if record is None:
                return
            record["status"] = "running"
        try:
            result = self._fire_job(job, manual=True)
        except Exception:
            # _fire_job only raises when the store itself is broken
            # (a consume that cannot persist) — that is a failed run,
            # not a failed trigger, so no retry is scheduled and no
            # fake "failed" row is recorded; the owner hears about it
            # through the log and the run record.
            logger.exception(
                "cron queued manual run failed (run id=%s job id=%s title=%r)",
                run_id,
                job_id,
                job.get("title"),
            )
            result = {"ok": False, "ran": False, "reason": "failed", "jobId": job_id}
        self._finish_manual_run(run_id, result)

    def enqueue_job_run(self, job_id: Any) -> Dict[str, Any]:
        """Queue one job to run now, and return at once (Run 91).

        OpenClaw's ``enqueueRun``: the acknowledgement follows the
        durable request, the execution belongs to cron. The caller
        gets ``{"ok", "enqueued": True, "runId", "jobId"}`` immediately
        — even a macro that runs for minutes no longer blocks the
        HTTP handler that asked for it — and follows the run with
        ``get_manual_run`` / ``wait_for_manual_run``. The preflight is
        run_job_now's (missing → ``not_found``, disabled →
        ``disabled``) plus the same active-hours bypass, untouched
        ``next_run_at`` and one-shot consume, because the worker fires
        through the same ``_fire_job(job, manual=True)``. The job is
        re-validated at fire time (see _process_manual_run), so a pause
        or delete between enqueue and fire is honoured. Works while the
        poll loop is stopped — the worker is independent of it.

        Run 93 — per-job queueing, beyond OpenClaw: OpenClaw's
        preflight refuses a manual run while the same job is already
        running (``inspectManualRunPreflight`` → ``"already-running"``,
        and its on-exit path only waits and retries); Elora queues it
        instead. A repeat run admitted while the first is still firing
        waits in the queue and fires when the first finishes — the
        serial worker plus the in-flight guard in ``_fire_job`` make
        two fires of one job impossible, so a double-click (or a
        retrying agent tool) can never replay a macro twice at once.
        The queue is bounded per job (``MAX_QUEUED_MANUAL_RUNS_PER_JOB``
        waiting runs; the running one does not count) — past the cap
        the enqueue is refused with reason ``"queue-full"`` and no
        record is created, so a stuck trigger cannot pile up
        unlimited repeats. The cap check and the admission happen
        under one lock, so two racing enqueues cannot both slip past
        it.
        """
        try:
            jid = int(job_id)
        except (TypeError, ValueError):
            return {"ok": False, "ran": False, "reason": "not_found", "jobId": job_id}
        job = self._get_job(jid)
        if job is None:
            return {"ok": False, "ran": False, "reason": "not_found", "jobId": jid}
        if not job.get("enabled"):
            logger.info(
                "cron manual run refused: job is disabled (job id=%s title=%r)",
                jid,
                job.get("title"),
            )
            return {"ok": True, "ran": False, "reason": "disabled", "jobId": jid}
        run_id = f"cron-run-{uuid.uuid4().hex[:12]}"
        with self._manual_runs_lock:
            # Run 93: the queue, not a refusal, is the answer to a
            # job that is already firing — count only the runs still
            # waiting, and refuse only when the per-job queue is full.
            queued = sum(
                1
                for record in self._manual_runs.values()
                if record.get("jobId") == jid and record.get("status") == "queued"
            )
            if queued >= MAX_QUEUED_MANUAL_RUNS_PER_JOB:
                logger.info(
                    "cron manual run refused: job already has %d runs queued "
                    "(job id=%s title=%r)",
                    queued,
                    jid,
                    job.get("title"),
                )
                return {
                    "ok": True,
                    "ran": False,
                    "reason": "queue-full",
                    "jobId": jid,
                    "queuedCount": queued,
                }
            self._manual_runs[run_id] = {
                "runId": run_id,
                "jobId": jid,
                "status": "queued",
                "result": None,
                "createdAtMs": int(time.time() * 1000),
                "finishedAtMs": None,
            }
            self._manual_run_events[run_id] = threading.Event()
            self._prune_manual_runs_locked()
            admitted = dict(self._manual_runs[run_id])
            # Run 94 — the admission answer says where the run
            # stands: its 1-based position among the job's waiting
            # runs, how many runs must fire before it, and how many
            # are waiting in total. Computed under the same lock as
            # the admission, before the queue put, so the numbers
            # describe this exact admission — the worker cannot have
            # picked the run up yet. The position is NOT stored in
            # the record: it is live-only and recomputed on read.
            state = self._manual_queue_state_locked(jid, run_id)
            queue_position = state["queuePosition"]
            runs_ahead = state["runsAhead"]
            queued_count = state["queuedCount"]
            # Run 103 — durable-first "queued" (Run 102 limitation
            # (79)): the durable commit happens under the SAME lock
            # hold as the admission, so no reader can ever see this
            # record as "queued" while the store still lacks the row
            # — a crash in that window used to lose the run entirely
            # (it existed only in memory). The persist is one SQLite
            # INSERT and best-effort (a store that cannot persist
            # never blocks the enqueue, Run 92); it takes only the
            # store lock, and the store never calls back into the
            # scheduler, so no lock order can cycle here. The queue
            # put still happens after the lock releases, as before.
            self._persist_manual_run(admitted)
        self._ensure_manual_worker()
        self._manual_queue.put((run_id, jid))
        return {
            "ok": True,
            "enqueued": True,
            "runId": run_id,
            "jobId": jid,
            "queuePosition": queue_position,
            "runsAhead": runs_ahead,
            "queuedCount": queued_count,
        }

    def get_manual_run(self, run_id: Any) -> Optional[Dict[str, Any]]:
        """One queued manual run's record, or None when unknown.

        Unknown covers a bad id and a record lost to the finished-
        records cap. A restart no longer loses records (Run 92): a
        run missing from the in-memory cache is read back from the
        durable store — finished and interrupted runs survive it, so
        the dashboard keeps showing what happened to the run it
        asked for. The fallback returns a copy and never re-caches:
        a record the cap pruned from memory stays pruned.

        Run 94 — the record carries its live queue position while it
        is still waiting: ``queuePosition`` (1-based among the job's
        waiting runs), ``runsAhead`` (runs that must fire first) and
        ``queuedCount`` (waiting runs in total), recomputed under the
        records lock on every read, so the dashboard's poll sees the
        position move as earlier runs finish. A settled record has
        no position — ``queuePosition`` is None and the counts are 0
        — and a durable record read back from the store carries the
        same settled shape, because queue state is live-only.
        """
        if not isinstance(run_id, str):
            return None
        with self._manual_runs_lock:
            record = self._manual_runs.get(run_id)
            if record is not None:
                out = dict(record)
                state = self._manual_queue_state_locked(record.get("jobId"), run_id)
                out["queuePosition"] = state["queuePosition"]
                out["runsAhead"] = state["runsAhead"]
                out["queuedCount"] = state["queuedCount"]
                return out
        try:
            getter = getattr(self.store, "get_manual_run", None)
            if getter is not None:
                stored = getter(run_id)
                if stored is not None:
                    # Settled durable record: no live queue state.
                    out = dict(stored)
                    out["queuePosition"] = None
                    out["runsAhead"] = 0
                    out["queuedCount"] = 0
                    return out
                return None
        except Exception:
            logger.exception(
                "cron manual run lookup failed in store (run id=%s); treating as unknown",
                run_id,
            )
        return None

    def wait_for_manual_run(
        self, run_id: Any, timeout_sec: Optional[float] = None
    ) -> Optional[Dict[str, Any]]:
        """Block until one queued manual run settles; its result dict.

        OpenClaw's ``waitForManualRun`` returns a bool; Elora returns
        the run's result (the ``run_job_now`` shape) so a caller that
        waited — the agent tool — can report the outcome instead of
        just "settled". ``None`` means the wait timed out (the run is
        still queued/running — poll it again) or the run id is unknown.
        ``timeout_sec=None`` waits forever; a caller that must not
        block forever passes a bound, like the agent tool's 120s.
        (One narrow edge: a run that settles and is then pruned by
        the finished-records cap before the waiter reads it also
        returns None — the caller treats it as unknown, never as
        still queued.) A run recovered from the durable store after
        a restart (Run 92) has no live event: a settled one returns
        its stored result at once, an unfinished one was already
        marked interrupted by recovery, so it returns that result —
        unless it was resumed (Run 99), in which case it has a live
        event and waits like any queued run.
        """
        if not isinstance(run_id, str):
            return None
        with self._manual_runs_lock:
            event = self._manual_run_events.get(run_id)
        if event is None:
            # No live event: either the run settled before this
            # process started (durable record) or the id is unknown.
            # A settled durable record answers at once; anything
            # else is unknown, never "still queued".
            stored = self.get_manual_run(run_id)
            if stored is not None and stored.get("result") is not None:
                return dict(stored["result"])
            return None
        if not event.wait(timeout_sec):
            return None
        record = self.get_manual_run(run_id)
        if record is None or record.get("result") is None:
            return None
        return dict(record["result"])

    def _handle_trigger_failure(self, job: Dict[str, Any], exc: BaseException) -> Dict[str, Any]:
        """Decide retry vs final failure after on_trigger raised (Run 81).

        Retries already used = the job's stored ``retry_count`` (0 on the
        first failure). A transient failure with budget left queues a
        retry with exponential backoff and records
        ``failed_retry_scheduled``; anything else is final: record
        ``failed``, disable a one-shot job (it has no next occurrence),
        retire a spent budgeted job at once (Run 108 — the failure
        settle point, mirroring Run 107's success settle point; a job
        whose final retry failed must not sit enabled until the next
        poll, and the retire is conditional so a job with budget left
        is untouched), and alert the owner via ``on_permanent_failure``.

        Returns the classifier hint (``{"retryable", "category"}``) so
        a caller that reports the run — a manual run's result dict
        (Run 89) — can say *why* it failed; the poll loop ignores it.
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
                    return hint
                logger.warning(
                    "cron job trigger failed (%s) but the job is gone "
                    "(job id=%s title=%r); no retry possible",
                    hint["category"],
                    job.get("id"),
                    job.get("title"),
                )
                # The job was deleted between poll and failure: there is
                # nothing to record or alert about — its failure is moot.
                return hint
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
        # Run 108 — retire a spent job the moment its final attempt
        # fails (Run 105 limitation (85)): the failure settle point,
        # mirroring the success settle point in _fire_job (Run 107).
        # OpenClaw retires in the launch transaction itself, so a
        # failed final attempt never leaves the job enabled there
        # either; Elora retires here, at the earliest moment the
        # outcome is known. The retire is conditional — a job with
        # budget left, or an unlimited job, stays enabled for its
        # next occurrence, as it should.
        self._retire_if_exhausted(job["id"])
        self._alert_permanent_failure(job, hint["category"], attempts)
        return hint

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
        # Run 92: recover durable manual-run records before polling
        # starts — a restart must not silently drop the run the owner
        # asked for (see recover_manual_runs).
        self.recover_manual_runs()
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
                # occurrence. A one-shot job has no next occurrence of its
                # own — but it is NOT consumed by the skip any more (Run
                # 110, below): it is deferred to the next window opening
                # instead, so the skip is recorded in cron_runs and the
                # job still fires. Run 106: the skip spends no run of the
                # budget — the spend happens in _fire_job, which this
                # branch never reaches — so a job whose occurrences keep
                # falling outside its window keeps its full budget for
                # the occurrences that do land inside it. A stored window
                # that no longer parses (hand-edited DB) fails OPEN
                # with a warning: a corrupt string must not silently
                # kill a job forever.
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
                now_job = (
                    now_in_timezone(job_tz, self._now_fn())
                    if window is not None
                    else None
                )
                if window is not None and not is_within_active_hours(
                    window[0], window[1], now_job
                ):
                    logger.info(
                        "cron job skipped: outside active hours %s "
                        "(job id=%s title=%r)",
                        window_raw,
                        job.get("id"),
                        job.get("title"),
                    )
                    deferred_ms = None
                    if job.get("is_retry"):
                        # The pending retry is swallowed by policy, not by
                        # failure — reset its count so the next real failure
                        # starts from a clean budget.
                        self._clear_retry(job["id"])
                    if str(job.get("schedule_type")) == "once":
                        self._record_run(job["id"], SKIPPED_OUTSIDE_ACTIVE_HOURS)
                        # Run 110 — OpenClaw admission-deferral
                        # (timer-execution.ts: a rejected "at" run is
                        # admissionDeferred, and jobs-scheduling.ts
                        # earlierUserWindowRetry wakes the timer at the
                        # first active minute): a fresh one-shot
                        # skipped by active hours is deferred to the
                        # next window opening instead of being consumed
                        # by the poll claim — tomorrow 08:00, not never.
                        # A skipped retry is NOT deferred: it is the
                        # same failed occurrence's re-attempt, and
                        # deferring it would fight the retry ladder
                        # (Run 81) — it keeps the old behaviour (skip
                        # recorded, retry cleared above, job stays
                        # disabled). A deferral that cannot be computed
                        # (DST gap with no opening in 3 days) or
                        # persisted (old store double, broken store)
                        # also keeps the old behaviour — the skip
                        # stands, the job is consumed, nothing raises.
                        if not job.get("is_retry"):
                            candidate = self._next_window_open_ms(
                                window, now_job, job_tz, job.get("id")
                            )
                            if candidate is not None and self._defer_one_shot(
                                job["id"], candidate
                            ):
                                deferred_ms = candidate
                                logger.info(
                                    "cron job deferred to next active-hours "
                                    "window (job id=%s title=%r, deferredTo=%s)",
                                    job.get("id"),
                                    job.get("title"),
                                    deferred_ms,
                                )
                    # Run 85: a recurring skip used to leave no trace at
                    # all except this log line (Run 80 limitation (29));
                    # now every skip — once or recurring — is visible to
                    # hooks, which can log it, count it, or nudge the
                    # owner about a window that keeps swallowing a job.
                    # A deferred one-shot carries its new run time, so
                    # a hook can say when it will fire instead.
                    self._emit_event(
                        CRON_JOB_SKIPPED,
                        self._job_payload(
                            job,
                            reason=SKIP_REASON_OUTSIDE_ACTIVE_HOURS,
                            activeHours=window_raw,
                            **(
                                {"deferredTo": deferred_ms}
                                if deferred_ms is not None
                                else {}
                            ),
                        ),
                    )
                    continue
                # Run 89: the per-job fire lives in _fire_job now, shared
                # with a manual run — same trigger, same retry/failure
                # handling, same triggered event. The result dict is for
                # the manual caller; the poll loop ignores it (a
                # crashing job must not kill the rest of the batch).
                self._fire_job(job)
            # Sleep in 0.5s slices so stop() is noticed quickly. At least
            # one slice: a sub-0.5s poll interval used to sleep zero times
            # and busy-spin the loop.
            for _ in range(max(1, int(self.poll_interval_sec * 2))):
                if not self._running:
                    break
                time.sleep(0.5)
