"""Bundled hook: cron-logger (Run 85, extended Run 86, Run 87, Run 88, Run 89, Run 110).

Elora's own cron lifecycle events — ``cron:job:triggered`` /
``cron:job:skipped`` / ``cron:job:retry`` / ``cron:job:failed`` (Run 85)
plus the CRUD events ``cron:job:created`` / ``cron:job:updated`` /
``cron:job:deleted`` (Run 86) plus the outcome event
``cron:job:completed`` (Run 87) plus the update fields (Run 88) plus the
manual-run flag (Run 89) plus the deferral time (Run 110) — each become one JSON line in
``<log_dir>/hooks.jsonl``. Only the event name, the job id, the schedule
shape and the outcome fields are recorded —
the instruction text is never written to the log (the privacy rule from
the session-logger: a hook log is an audit trail, not a transcript).

``handle`` takes the 3-argument form so it receives the registry's
context (``log_dir``). Without a ``log_dir`` in the context the hook
skips cleanly instead of guessing a path.
"""

import json
import time
from pathlib import Path


def handle(event, payload, context):
    log_dir = (context or {}).get("log_dir")
    if not log_dir:
        return {"skipped": "no log_dir in hook context"}
    payload = payload or {}
    entry = {
        "ts": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime()),
        "event": event,
        "jobId": payload.get("jobId"),
        "scheduleType": payload.get("scheduleType"),
        "isRetry": payload.get("isRetry"),
    }
    title = payload.get("title")
    if isinstance(title, str):
        entry["titleLength"] = len(title)
    for key in (
        "reason",
        "activeHours",
        "category",
        "attempt",
        "attempts",
        "delaySec",
        # Run 86 — CRUD fields: the schedule a job was created with,
        # and the flag a toggle set. Both are schedule shape, never
        # instruction text.
        "scheduleValue",
        "enabled",
        # Run 88 — update fields: which fields an update changed
        # (field names only) plus the new zone / stagger window.
        # ``changed`` never carries a value, only names — the
        # instruction text stays out of the log.
        "changed",
        "timezone",
        "staggerMs",
        # Run 87 — outcome fields: whether the handoff succeeded and
        # the recorded outcome label. The label is a fixed status
        # string (e.g. "Macro executed"), never instruction text.
        "ok",
        "outcome",
        # Run 89 — manual-run flag: only present on a triggered /
        # completed pair that came from a manual run (dashboard "Run
        # now" / run_reminder tool), never on a scheduled fire.
        "manual",
        # Run 110 — deferral: the epoch ms a skipped one-shot was
        # deferred to (its next window opening), so the log says when
        # it will fire instead of just that it was skipped.
        "deferredTo",
    ):
        if payload.get(key) is not None:
            entry[key] = payload[key]
    path = Path(log_dir)
    path.mkdir(parents=True, exist_ok=True)
    with open(path / "hooks.jsonl", "a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
    return {"logged": True}
