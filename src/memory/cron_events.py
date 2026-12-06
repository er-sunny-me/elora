"""Cron job lifecycle hook event names + the shared sanitized payload builder (Run 86).

The four outcome events (``triggered`` / ``skipped`` / ``retry`` /
``failed``) came from Run 85; the three CRUD events (``created`` /
``updated`` / ``deleted``) are new here. OpenClaw has no cron hook
events at all — its cron failures go to failure alerts
(``src/cron/failure-notification-text.ts``) and webhooks
(``cron:run-outcome-notice``), and its mutations go through the cron
service with a mutation-completion guard
(``src/cron/mutation-completion.ts``: ``cron.add`` / ``cron.update`` /
``cron.remove``) plus config revisions — no hook is ever told a job
was created, changed or removed. So all seven names are Elora's own,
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
#: disable). Scheduler-internal state changes (retry re-enable, poll
#: advance, disable-on-final-failure) do NOT fire this; they are
#: bookkeeping, and the outcome events already describe them.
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
