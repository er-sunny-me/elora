"""Cron job lifecycle hook event names + the shared sanitized payload builder (Run 86).

The four outcome events (``triggered`` / ``skipped`` / ``retry`` /
``failed``) came from Run 85; the three CRUD events (``created`` /
``updated`` / ``deleted``) came from Run 86; the real-outcome event
(``completed``) came from Run 87. OpenClaw has no cron hook
events at all — its cron failures go to failure alerts
(``src/cron/failure-notification-text.ts``) and webhooks
(``cron:run-outcome-notice``), and its mutations go through the cron
service with a mutation-completion guard
(``src/cron/mutation-completion.ts``: ``cron.add`` / ``cron.update`` /
``cron.remove``) plus config revisions — no hook is ever told a job
was created, changed or removed. So all eight names are Elora's own,
in the ``family:thing:verb`` shape of the rest of KNOWN_EVENTS.

One canonical home for the names and the payload discipline, shared
by the scheduler (which fires the outcome events) and the store
(which fires the CRUD events): the job dict carries the reminder's
instruction text, which a hook must never see (the session-logger
privacy rule — a hook log is an audit trail, not a transcript). Only
the id, the title, the schedule shape and the event's own fields are
passed on; anything a caller adds via ``extra`` must be equally free
of instruction text. ``scheduleValue`` (``"09:00"`` / ``"0 9 * * *"``)
is schedule shape, not instruction, so it may travel as an extra.
"""

from typing import Any, Dict

#: A job was created (store: create_cron_job — dashboard, agent tool,
#: macro scheduler all go through it).
CRON_JOB_CREATED = "cron:job:created"
#: A job was changed by its owner (store: toggle_cron_job — enable /
#: disable — or update_cron_job, Run 88, which carries ``changed``
#: plus the new schedule shape). Scheduler-internal state changes
#: (retry re-enable, poll advance, disable-on-final-failure) do NOT
#: fire this; they are bookkeeping, and the outcome events already
#: describe them.
CRON_JOB_UPDATED = "cron:job:updated"
#: A job was deleted (store: delete_cron_job).
CRON_JOB_DELETED = "cron:job:deleted"
#: A due job fired (scheduler, Run 85).
CRON_JOB_TRIGGERED = "cron:job:triggered"
#: A due job was skipped outside its active-hours window (scheduler, Run 85).
CRON_JOB_SKIPPED = "cron:job:skipped"
#: A transient trigger failure was queued for a retry (scheduler, Run 85).
CRON_JOB_RETRY = "cron:job:retry"
#: A job failed permanently or exhausted its retries (scheduler, Run 85).
CRON_JOB_FAILED = "cron:job:failed"
#: A fired job reached its real outcome (app.py record point, Run 87).
#: ``triggered`` only says the job fired — it is emitted when
#: ``on_trigger`` returns, so a trigger that returns and then fails
#: (a macro that errored, a Mercury submission that was refused)
#: still looks like a success. ``completed`` carries the outcome the
#: app actually recorded in ``cron_runs`` (``ok`` + the outcome label),
#: so a hook can count real successes and failures. OpenClaw has no
#: such hook either — its run outcomes go to failure alerts
#: (``src/cron/service/failure-alerts.ts``: ``deliveryOutcomeLine``)
#: and finished notifications
#: (``gateway/server-cron-notifications.ts``:
#: ``dispatchGatewayCronFinishedNotifications``), never to a hook.
CRON_JOB_COMPLETED = "cron:job:completed"

#: Outcome labels ``_on_cron_triggered`` (app.py) records for a
#: trigger that was handed off successfully. The label is the exact
#: string stored in ``cron_runs``; ``classify_trigger_outcome``
#: below maps it to ``ok`` so the app never has to duplicate the
#: branch logic in a second place.
_TRIGGER_SUCCESS_OUTCOMES = frozenset(
    {
        "Reminder triggered",
        "Macro executed",
        "Action executed",
        "Sent to live session",
        "Submitted to Mercury",
    }
)


def classify_trigger_outcome(outcome: str) -> bool:
    """Whether a recorded trigger outcome counts as a success.

    True only for the known success labels above. Anything else —
    ``"Macro failed (...)"``, ``"Action failed"``,
    ``"Submission failed"``, an empty string, or a label a future
    run adds without updating this set — is False: fail-closed, so
    an unknown outcome is counted as a failure rather than silently
    reported as a success. (The failure labels carry a free-text
    suffix, e.g. the macro's error list, so they are matched by
    exclusion here, not by prefix — the success set is closed and
    small, the failure set is open-ended.)

    Note on semantics: ``ok=True`` means the trigger was handed off
    successfully — the toast was shown, the macro ran, the action
    ran, or the prompt reached the live session / Mercury. For the
    live-session and Mercury branches it does NOT mean the agent
    later did the task: that delivery is asynchronous and its own
    outcome is not tracked here.
    """
    return outcome in _TRIGGER_SUCCESS_OUTCOMES


def job_event_payload(job: Dict[str, Any], **extra: Any) -> Dict[str, Any]:
    """A hook payload for ``job``: identity + outcome fields only.

    ``job`` may be a store row (``id`` / ``title`` / ``schedule_type``)
    or a scheduler job dict (same keys plus ``is_retry``); missing keys
    read as ``None`` / ``False`` instead of raising, so a caller can
    never break an emit with a half-filled dict.
    """
    payload: Dict[str, Any] = {
        "jobId": job.get("id"),
        "title": job.get("title"),
        "scheduleType": job.get("schedule_type"),
        "isRetry": bool(job.get("is_retry")),
    }
    payload.update(extra)
    return payload
