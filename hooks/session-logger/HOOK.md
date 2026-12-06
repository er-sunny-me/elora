---
name: session-logger
description: Logs session and message lifecycle events (event name, mode, text lengths only) as JSON lines for later inspection.
events: [session:*, message:received, message:replied]
---

# session-logger

OpenClaw's bundled `command-logger` hook, adapted for Elora: every
session/message lifecycle event becomes one JSON line in
`<log_dir>/hooks.jsonl` (the registry's `log_dir`, passed via the hook
context).

**Privacy rule (OpenClaw's, kept):** message bodies are never logged —
only the event name, the mode, and the *length* of the text. The log is
an audit trail of what happened, not a transcript.
