---
name: cron-logger
description: Logs cron job lifecycle events (event, job id, schedule shape, outcome fields only) as JSON lines for later inspection.
events: [cron:*]
---

# cron-logger

Elora's own cron lifecycle events (Run 85 — OpenClaw has no cron hook
events; its cron failures go to failure alerts and webhooks instead;
Run 86 added the CRUD events, Run 87 the outcome event): every
triggered / skipped / retry / failed / created / updated / deleted /
completed job becomes one JSON line in `<log_dir>/hooks.jsonl` (the
registry's `log_dir`, passed via the hook context), next to the
session-logger lines. A `completed` line carries `ok` (did the
handoff succeed) and the recorded outcome label — `triggered` only
says the job fired. An `updated` line carries `changed` (the field
names an update touched — names only, never values) plus the new
schedule shape when the schedule itself moved. A `triggered` /
`completed` pair from a manual run (Run 89 — dashboard "Run now" /
`run_reminder` tool) carries `manual: true`, so a manual test-fire
can be told apart from a scheduled one.

**Privacy rule (the session-logger's, kept):** a job's instruction text
is never logged — only the event name, the job id, the schedule shape,
and the outcome fields (reason, category, attempt, delay, ok,
outcome). The log is an audit trail of what happened to a job, not a
transcript of what it was told to do.
