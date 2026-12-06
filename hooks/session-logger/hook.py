"""Bundled hook: session-logger (Run 71).

OpenClaw's bundled ``command-logger`` hook, adapted for Elora: every
session/message lifecycle event becomes one JSON line in
``<log_dir>/hooks.jsonl``. Only the event name, the mode, and text
*lengths* are recorded — message bodies are never written to the log
(the privacy rule from OpenClaw's hooks doc: keep only the minimum the
side effect needs).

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
    entry = {
        "ts": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime()),
        "event": event,
        "mode": (payload or {}).get("mode"),
    }
    text = (payload or {}).get("text")
    if isinstance(text, str):
        entry["textLength"] = len(text)
    reply = (payload or {}).get("reply")
    if isinstance(reply, str):
        entry["replyLength"] = len(reply)
    owner = (payload or {}).get("owner")
    if owner:
        entry["owner"] = owner
    source = (payload or {}).get("source")
    if source:
        entry["source"] = source
    trigger = (payload or {}).get("trigger")
    if trigger:
        entry["trigger"] = trigger
    path = Path(log_dir)
    path.mkdir(parents=True, exist_ok=True)
    with open(path / "hooks.jsonl", "a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
    return {"logged": True}
