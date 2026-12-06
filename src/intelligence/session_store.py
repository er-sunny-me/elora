"""Durable text-mode session persistence for Elora.

Ported idea (Run 73, NEW MANDATE): OpenClaw's session store —
``docs/reference/session-management-compaction/store.md`` and
``src/agents/sessions/session-compaction-persistence.ts`` in the local
OpenClaw clone (``~/workspace/agent-refs/openclaw``, MIT-licensed).

What OpenClaw does: session rows and transcript events live in a
per-agent SQLite store on disk; compaction summaries stay in the
transcript as ``compaction`` entries (summary + ``firstKeptEntryId`` +
``tokensBefore``), so a restart rebuilds model context from the
checkpoint plus the messages after it. History readers use bounded
tail reads, and a failed or corrupt store never takes the Gateway down
— reads degrade, writes are best-effort.

Elora's version, adapted to Elora's own architecture (from-scratch
Python, no OpenClaw code copied):

- The persisted thing is the same text-mode session Run 72 compacts:
  ``RosePcBackend._text_history`` plus the ``TranscriptCompactor``
  checkpoint (summary + stats). Elora has exactly one shared text
  session ("main"), not OpenClaw's per-agent tree, so one JSON file
  next to the memory DB (``02_Database/text-session.json``) is the
  honest shape — no SQLite store for a single session.
- Writes are atomic (temp file + ``os.replace`` — the same pattern
  ``save_settings`` already uses), so a crash mid-write can never
  leave a half-written session behind.
- Loads are defensive: missing file, corrupt JSON, wrong version or a
  malformed history all return ``None`` with a warning log, never an
  exception. A bad session file must never break boot — the turn just
  starts with empty history, exactly like OpenClaw's degrade-on-a-bad-
  store rule.
- The file carries a ``version`` so a future schema change can migrate
  instead of silently misreading old bytes.
- Privacy note: the file holds conversation text, same sensitivity as
  the memory DB it sits next to — it never leaves the PC, and it is
  never committed (it lives in the user workspace, outside the repo).
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
import time
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

#: Schema version of the session file. Bump when the payload shape
#: changes; ``load`` refuses anything else instead of misreading it.
SESSION_FILE_VERSION = 1

#: The one shared text-mode session Elora keeps (Mercury + Telegram
#: both read the same ``_text_history``).
DEFAULT_SESSION_ID = "main"

#: File name inside the workspace database dir (``02_Database``).
SESSION_FILE_NAME = "text-session.json"

#: History is capped to the app's own safety-net size on load, so a
#: hand-edited or future-version file can never restore an unbounded
#: tail (OpenClaw's bounded-tail-read idea).
MAX_RESTORED_MESSAGES = 24

#: Message roles the text history ever carries.
_VALID_ROLES = ("user", "assistant")


def default_session_path() -> str:
    """Default file path: next to the memory DB in the user workspace."""
    from src.core.workspace_manager import get_workspace_paths

    return os.path.join(
        get_workspace_paths()["db_dir"], SESSION_FILE_NAME
    )


class TextSessionStore:
    """One JSON file per session id holding the text-mode session.

    Payload shape::

        {
            "version": 1,
            "sessionId": "main",
            "updatedAt": 1733520000.0,
            "history": [{"role": "user", "content": "..."}, ...],
            "compactor": {
                "summary": "...",
                "compactions": 2,
                "qualityDegraded": false,
                "tokensSavedTotal": 1234,
                "lastCompactedAt": 1733519000.0,
            },
        }

    The ``compactor`` block is exactly what
    ``TranscriptCompactor.export_state()`` produces, so the checkpoint
    survives a restart together with the history it summarizes.
    """

    def __init__(self, path: Optional[str] = None) -> None:
        self.path = path or default_session_path()

    # -- writes --------------------------------------------------------
    def save(
        self,
        history: List[Dict[str, str]],
        compactor: Dict[str, Any],
        session_id: str = DEFAULT_SESSION_ID,
    ) -> bool:
        """Atomically persist one session. Never raises; returns False
        (and logs) when the file cannot be written."""
        payload = {
            "version": SESSION_FILE_VERSION,
            "sessionId": session_id,
            "updatedAt": time.time(),
            "history": [
                {"role": str(m.get("role") or ""), "content": str(m.get("content") or "")}
                for m in (history or [])
            ],
            "compactor": dict(compactor or {}),
        }
        folder = os.path.dirname(self.path)
        temp_name = None
        try:
            os.makedirs(folder, exist_ok=True)
            with tempfile.NamedTemporaryFile(
                "w", encoding="utf-8", dir=folder, delete=False
            ) as f:
                temp_name = f.name
                json.dump(payload, f, indent=2, ensure_ascii=False)
            os.replace(temp_name, self.path)
            return True
        except Exception:
            logger.warning("Text session save failed", exc_info=True)
            return False
        finally:
            if temp_name and os.path.exists(temp_name):
                try:
                    os.unlink(temp_name)
                except OSError:
                    pass

    # -- reads ---------------------------------------------------------
    def load(self, session_id: str = DEFAULT_SESSION_ID) -> Optional[Dict[str, Any]]:
        """Load one session, or ``None`` when there is nothing usable
        on disk (missing, corrupt, wrong version, malformed history).
        Never raises."""
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                payload = json.load(f)
        except FileNotFoundError:
            return None
        except Exception:
            logger.warning("Text session file unreadable; starting fresh", exc_info=True)
            return None
        return self._validate(payload, session_id)

    def _validate(
        self, payload: Any, session_id: str
    ) -> Optional[Dict[str, Any]]:
        if not isinstance(payload, dict):
            logger.warning("Text session file is not an object; starting fresh")
            return None
        if payload.get("version") != SESSION_FILE_VERSION:
            logger.warning(
                "Text session file version %r is not %d; starting fresh",
                payload.get("version"),
                SESSION_FILE_VERSION,
            )
            return None
        if payload.get("sessionId", session_id) != session_id:
            logger.warning("Text session file is for another session; starting fresh")
            return None
        history = payload.get("history")
        if not isinstance(history, list):
            logger.warning("Text session file has no history list; starting fresh")
            return None
        clean: List[Dict[str, str]] = []
        for message in history:
            if not isinstance(message, dict):
                logger.warning("Text session file has a malformed message; starting fresh")
                return None
            role = message.get("role")
            content = message.get("content")
            if role not in _VALID_ROLES or not isinstance(content, str):
                logger.warning("Text session file has a malformed message; starting fresh")
                return None
            clean.append({"role": role, "content": content})
        compactor = payload.get("compactor")
        if compactor is not None and not isinstance(compactor, dict):
            logger.warning("Text session file has a malformed compactor block; starting fresh")
            return None
        # Bounded tail: the app itself caps history at 24, so an older
        # or hand-edited file restores at most that many newest turns.
        if len(clean) > MAX_RESTORED_MESSAGES:
            clean = clean[-MAX_RESTORED_MESSAGES:]
        return {
            "sessionId": session_id,
            "updatedAt": payload.get("updatedAt"),
            "history": clean,
            "compactor": dict(compactor or {}),
        }

    # -- maintenance ---------------------------------------------------
    def clear(self, session_id: str = DEFAULT_SESSION_ID) -> bool:
        """Delete the session file. Missing file counts as cleared;
        never raises."""
        try:
            os.unlink(self.path)
            return True
        except FileNotFoundError:
            return True
        except Exception:
            logger.warning("Text session clear failed", exc_info=True)
            return False
