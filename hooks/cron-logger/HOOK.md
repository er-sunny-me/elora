---
name: cron-logger
description: Logs cron job lifecycle events (event, job id, schedule shape, outcome fields only) as JSON lines for later inspection.
events: [cron:*]
---

# cron-logger

Elora's own cron lifecycle events (Run 85 — OpenClaw has no cron hook
events; its cron failures go to failure alerts and webhooks instead;
Run 86 added the CRUD events): every triggered / skipped / retry /
failed / created / updated / deleted job becomes one JSON line in
`<log_dir>/hooks.jsonl` (the registry's `log_dir`, passed via the hook
context), next to the session-logger lines.

**Privacy rule (the session-logger's, kept):** a job's instruction text
is never logged — only the event name, the job id, the schedule shape,
and the outcome fields (reason, category, attempt, delay). The log is
an audit trail of what happened to a job, not a transcript of what it
was told to do.
