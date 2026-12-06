"""Durable text-mode session persistence for Elora.

Ported idea (Run 73, NEW MANDATE): OpenClaw's session store —
``docs/reference/session-management-compaction/store.md`` and
``src/agents/sessions/session-compaction-persistence.ts`` in the local
OpenClaw clone (``~/workspace/agent-refs/openclaw``, MIT-licensed).

Run 76 extends it with OpenClaw's sessionId model
(``docs/reference/session-management-compaction/schema.md``): one
``sessionKey`` points at a current ``sessionId``; ``/new`` (``/reset``)
records a reset boundary — a fresh session window — while older
sessions stay stored and resumable. Elora's version, adapted to
Elora's own architecture (from-scratch Python, no OpenClaw code
copied):

- Sessions live in one directory next to the memory DB
  (``02_Database/text-sessions/``), one JSON file per session id:
  ``text-session-<id>.json``. The persisted thing per session is the
  same as Run 73: the text-mode history plus the ``TranscriptCompactor``
  checkpoint (summary + stats), so a restart rebuilds context from
  the checkpoint plus the messages after it.
- ``list_sessions()`` is the inventory: id, label, created/updated
  timestamps, message count, compaction count — the dashboard and
  Telegram ``/sessions`` read this, never the files directly.
- Run 77 adds OpenClaw's ``session.reset`` policy
  (``evaluate_session_reset`` in this module): a session can roll
  over automatically on the next user message after a daily local-
  hour boundary or an idle window — checked only on user turns, so
  no system event ever extends freshness.
- New ids are minted by ``create_session()`` (``s-<UTC stamp>-<hex>``);
  ids are validated against a slug pattern everywhere, so a session
  id from the dashboard can never escape the sessions directory
  (``../`` is rejected, never joined).
- Writes are atomic (temp file + ``os.replace`` — the same pattern
  ``save_settings`` already uses), so a crash mid-write can never
  leave a half-written session behind.
- Loads are defensive: missing file, corrupt JSON, wrong version or a
  malformed history all return ``None`` with a warning log, never an
  exception. A bad session file must never break boot — the turn just
  starts with empty history, exactly like OpenClaw's degrade-on-a-bad-
  store rule.
- Migration: Run 73 kept the single "main" session at
  ``02_Database/text-session.json``. ``load("main")`` still reads that
  legacy file when no new-style file exists yet, and the first
  successful ``save("main")`` moves it (deletes the legacy file after
  the atomic write lands). One owner, one cutover — no dual writes.
- The file carries a ``version`` so a future schema change can migrate
  instead of silently misreading old bytes.
- Privacy note: the files hold conversation text, same sensitivity as
  the memory DB they sit next to — they never leave the PC, and they
  are never committed (they live in the user workspace, outside the
  repo).
"""

from __future__ import annotations

import json
import logging
import os
import re
import tempfile
import time
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

#: Schema version of the session file. Bump when the payload shape
#: changes; ``load`` refuses anything else instead of misreading it.
SESSION_FILE_VERSION = 1

#: The one shared text-mode session Elora keeps (Mercury + Telegram
#: both read the same ``_text_history``).
DEFAULT_SESSION_ID = "main"

#: File name of the legacy single-session file (Run 73 layout).
SESSION_FILE_NAME = "text-session.json"

#: Directory name (inside the workspace database dir) holding one
#: JSON file per session id.
SESSIONS_DIR_NAME = "text-sessions"

#: History is capped to the app's own safety-net size on load, so a
#: hand-edited or future-version file can never restore an unbounded
#: tail (OpenClaw's bounded-tail-read idea).
MAX_RESTORED_MESSAGES = 24

#: Display label cap: a label is a short name, not a paragraph.
MAX_LABEL_CHARS = 80

#: Message roles the text history ever carries.
_VALID_ROLES = ("user", "assistant")

#: Session ids are file-name-safe slugs. Anything else (``../``,
#: empty, over-long) is rejected before it ever touches a path.
_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")

#: OpenClaw session.reset defaults (Run 77): the daily boundary is at
#: 04:00 local time; the idle window is off (0) until configured.
#: OpenClaw's own defaults are the same (``reset-policy.ts``:
#: ``DEFAULT_RESET_AT_HOUR = 4``, ``DEFAULT_IDLE_MINUTES = 0``).
DEFAULT_RESET_AT_HOUR = 4
DEFAULT_RESET_IDLE_MINUTES = 0

#: Modes Elora accepts for ``session_reset_mode`` — OpenClaw's
#: ``"none"`` is Elora's ``"manual"`` (the default: never auto-reset).
RESET_MODES = ("manual", "daily", "idle")

#: Sentinel for "leave the stored label untouched" (distinct from
#: ``None``, which clears it).
_UNSET: Any = object()


def default_session_path() -> str:
    """Legacy single-file path: next to the memory DB in the user
    workspace (Run 73 layout — kept for migration only)."""
    from src.core.workspace_manager import get_workspace_paths

    return os.path.join(
        get_workspace_paths()["db_dir"], SESSION_FILE_NAME
    )


def default_session_dir() -> str:
    """Directory holding one JSON file per session id."""
    from src.core.workspace_manager import get_workspace_paths

    return os.path.join(
        get_workspace_paths()["db_dir"], SESSIONS_DIR_NAME
    )


def is_valid_session_id(session_id: Any) -> bool:
    """True only for file-name-safe session-id slugs."""
    return isinstance(session_id, str) and bool(_SESSION_ID_RE.match(session_id))


def _clean_timestamp(value: Any) -> Optional[float]:
    """An epoch timestamp as a float, or None for anything unusable."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if value <= 0:
        return None
    return float(value)


def _resolve_at_hour(at_hour: Any) -> int:
    """The daily boundary hour, clamped to 0-23; garbage falls back to
    OpenClaw's default 4."""
    try:
        if at_hour is None:
            return DEFAULT_RESET_AT_HOUR
        return max(0, min(23, int(at_hour)))
    except (TypeError, ValueError):
        return DEFAULT_RESET_AT_HOUR


def evaluate_session_reset(
    created_at: Any,
    updated_at: Any,
    mode: Any,
    at_hour: Any = DEFAULT_RESET_AT_HOUR,
    idle_minutes: Any = DEFAULT_RESET_IDLE_MINUTES,
    now: Optional[float] = None,
) -> Optional[str]:
    """Is this text session stale under OpenClaw's session.reset policy?

    Ported idea (Run 77, NEW MANDATE): OpenClaw's
    ``evaluateSessionFreshness`` in ``src/config/sessions/reset-policy.ts``
    (local clone ``~/workspace/agent-refs/openclaw``, MIT-licensed) —
    adapted to Elora's stored timestamps (``createdAt`` = session start,
    ``updatedAt`` = last user interaction; Elora only persists on user
    turns, so no system event can extend freshness, which is OpenClaw's
    rule too). Returns ``"daily"``, ``"idle"``, or ``None`` (fresh).

    - ``mode`` ``"manual"`` (OpenClaw's ``"none"``, the default) or
      anything unrecognised: never stale.
    - ``"daily"``: stale when the session started before the most
      recent local-hour boundary (``at_hour``, default 4) — the new
      session starts on the next message after that boundary.
    - ``"idle"``: stale when the last interaction is more than
      ``idle_minutes`` ago (strictly past the expiry, as in OpenClaw).
    - Daily + idle both configured: whichever boundary went stale
      first wins (tie goes to ``"daily"``, as in OpenClaw's ``<=``).
    - An idle window of 0 (the default) disables the idle check, so
      ``"daily"`` mode alone never idle-expires — and ``"idle"`` mode
      with ``idle_minutes`` 0 never expires either (OpenClaw's own
      quirk, kept deliberately: pick a window to use idle mode).
    - Unusable timestamps (missing, wrong type, <= 0) never trigger a
      reset — a bad file must not throw the session away. A missing
      start falls back to the last interaction, and vice versa.
    """
    mode = str(mode or "").strip().lower()
    if mode not in ("daily", "idle"):
        return None
    moment = time.time() if now is None else now
    if isinstance(moment, bool) or not isinstance(moment, (int, float)):
        return None
    moment = float(moment)
    started = _clean_timestamp(created_at)
    last_touch = _clean_timestamp(updated_at)
    if started is None:
        started = last_touch
    if last_touch is None:
        last_touch = started
    if started is None or last_touch is None:
        return None
    stale_daily = False
    daily_boundary: Optional[float] = None
    if mode == "daily":
        hour = _resolve_at_hour(at_hour)
        local_now = datetime.fromtimestamp(moment)
        boundary = local_now.replace(hour=hour, minute=0, second=0, microsecond=0)
        if local_now < boundary:
            boundary = boundary - timedelta(days=1)
        daily_boundary = boundary.timestamp()
        stale_daily = started < daily_boundary
    idle_expires_at: Optional[float] = None
    try:
        window = float(idle_minutes) if idle_minutes is not None else 0
    except (TypeError, ValueError):
        window = 0
    if window > 0:
        idle_expires_at = last_touch + window * 60
    stale_idle = idle_expires_at is not None and moment > idle_expires_at
    if stale_daily and stale_idle:
        assert daily_boundary is not None and idle_expires_at is not None
        return "daily" if daily_boundary <= idle_expires_at else "idle"
    if stale_idle:
        return "idle"
    if stale_daily:
        return "daily"
    return None


def _clean_label(label: Any) -> Optional[str]:
    """A label as stored: stripped string, capped, or None (clear)."""
    if label is None:
        return None
    text = str(label).strip()
    if not text:
        return None
    return text[:MAX_LABEL_CHARS]


class TextSessionStore:
    """One JSON file per session id holding the text-mode session.

    Payload shape::

        {
            "version": 1,
            "sessionId": "main",
            "label": "Chrome research",   # optional display name
            "createdAt": 1733520000.0,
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

    Two construction modes (same behaviour for the "main" session):

    - ``TextSessionStore()`` — directory mode: sessions live in
      ``02_Database/text-sessions/`` (``text-session-<id>.json``).
    - ``TextSessionStore(path=<file>)`` — single-file mode, kept for
      tests and embedded use: the "main" session lives at exactly
      that path, other sessions beside it. The legacy fallback is
      disabled in this mode unless ``legacy_path`` is passed
      explicitly, so a test store can never see the real workspace.
    """

    def __init__(
        self,
        path: Optional[str] = None,
        directory: Optional[str] = None,
        legacy_path: Optional[str] = None,
    ) -> None:
        if path is not None:
            self.directory = os.path.dirname(os.path.abspath(path))
            self._main_path = path
            # Single-file mode: no legacy migration unless asked.
            self._legacy_path = legacy_path
        else:
            self.directory = directory or default_session_dir()
            self._main_path = os.path.join(
                self.directory, "text-session-%s.json" % DEFAULT_SESSION_ID
            )
            # Directory mode migrates the Run 73 single file by default.
            self._legacy_path = (
                legacy_path if legacy_path is not None else default_session_path()
            )

    # -- paths ---------------------------------------------------------
    def _file_for(self, session_id: str) -> Optional[str]:
        """File holding one session id, or None for an invalid id."""
        if not is_valid_session_id(session_id):
            logger.warning("Refusing invalid session id %r", session_id)
            return None
        if session_id == DEFAULT_SESSION_ID:
            return self._main_path
        return os.path.join(
            self.directory, "text-session-%s.json" % session_id
        )

    # -- writes --------------------------------------------------------
    def save(
        self,
        history: List[Dict[str, str]],
        compactor: Dict[str, Any],
        session_id: str = DEFAULT_SESSION_ID,
        label: Any = _UNSET,
    ) -> bool:
        """Atomically persist one session. Never raises; returns False
        (and logs) when the file cannot be written or the id is
        invalid. ``label`` left unset preserves the stored label;
        ``None`` clears it; a string sets it."""
        path = self._file_for(session_id)
        if path is None:
            return False
        now = time.time()
        existing = self._read_payload(path)
        if existing is not None and existing.get("sessionId") != session_id:
            logger.warning("Session file %s holds another id; not overwriting", path)
            return False
        if label is _UNSET:
            stored_label = (
                existing.get("label") if isinstance(existing, dict) else None
            )
        else:
            stored_label = _clean_label(label)
        created_at = None
        if isinstance(existing, dict):
            created_at = existing.get("createdAt")
        if not isinstance(created_at, (int, float)) or created_at <= 0:
            created_at = now
        payload: Dict[str, Any] = {
            "version": SESSION_FILE_VERSION,
            "sessionId": session_id,
            "createdAt": created_at,
            "updatedAt": now,
            "history": [
                {"role": str(m.get("role") or ""), "content": str(m.get("content") or "")}
                for m in (history or [])
            ],
            "compactor": dict(compactor or {}),
        }
        if stored_label:
            payload["label"] = stored_label
        folder = os.path.dirname(path)
        temp_name = None
        try:
            os.makedirs(folder, exist_ok=True)
            with tempfile.NamedTemporaryFile(
                "w", encoding="utf-8", dir=folder, delete=False
            ) as f:
                temp_name = f.name
                json.dump(payload, f, indent=2, ensure_ascii=False)
            os.replace(temp_name, path)
        except Exception:
            logger.warning("Text session save failed", exc_info=True)
            return False
        finally:
            if temp_name and os.path.exists(temp_name):
                try:
                    os.unlink(temp_name)
                except OSError:
                    pass
        # First successful save of "main" retires the Run 73 file:
        # the new file is already on disk, so deleting the legacy one
        # can never lose the session.
        if session_id == DEFAULT_SESSION_ID and self._legacy_path:
            try:
                if os.path.abspath(self._legacy_path) != os.path.abspath(path):
                    os.unlink(self._legacy_path)
            except FileNotFoundError:
                pass
            except OSError:
                logger.warning("Legacy session file could not be removed", exc_info=True)
        return True

    # -- reads ---------------------------------------------------------
    def load(self, session_id: str = DEFAULT_SESSION_ID) -> Optional[Dict[str, Any]]:
        """Load one session, or ``None`` when there is nothing usable
        on disk (missing, corrupt, wrong version, malformed history).
        Never raises. For "main", a missing new-style file falls back
        to the legacy Run 73 file, so an upgrade keeps the session."""
        path = self._file_for(session_id)
        if path is None:
            return None
        payload = self._read_payload(path)
        if payload is None and session_id == DEFAULT_SESSION_ID and self._legacy_path:
            payload = self._read_payload(self._legacy_path)
            if payload is not None:
                logger.info("Loaded text session 'main' from legacy file")
        return self._validate(payload, session_id)

    def _read_payload(self, path: str) -> Optional[Dict[str, Any]]:
        try:
            with open(path, "r", encoding="utf-8") as f:
                payload = json.load(f)
        except FileNotFoundError:
            return None
        except Exception:
            logger.warning("Text session file unreadable; starting fresh", exc_info=True)
            return None
        if not isinstance(payload, dict):
            logger.warning("Text session file is not an object; starting fresh")
            return None
        return payload

    def _validate(
        self, payload: Any, session_id: str
    ) -> Optional[Dict[str, Any]]:
        if payload is None:
            return None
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
        label = payload.get("label")
        if label is not None and not isinstance(label, str):
            logger.warning("Text session file has a malformed label; starting fresh")
            return None
        # Bounded tail: the app itself caps history at 24, so an older
        # or hand-edited file restores at most that many newest turns.
        if len(clean) > MAX_RESTORED_MESSAGES:
            clean = clean[-MAX_RESTORED_MESSAGES:]
        return {
            "sessionId": session_id,
            "label": _clean_label(label),
            "createdAt": payload.get("createdAt"),
            "updatedAt": payload.get("updatedAt"),
            "history": clean,
            "compactor": dict(compactor or {}),
        }

    # -- inventory -----------------------------------------------------
    def create_session(self, label: Optional[str] = None) -> str:
        """Mint a fresh session id (no file is written yet — the file
        appears on the first save, so an abandoned ``/new`` leaves no
        empty session behind). Ids are unique per directory."""
        for _ in range(5):
            candidate = "s-%s-%s" % (
                time.strftime("%Y%m%d-%H%M%S"),
                os.urandom(2).hex(),
            )
            path = self._file_for(candidate)
            if path is not None and not os.path.exists(path):
                return candidate
        # Practically unreachable (urandom suffix); never loop forever.
        return "s-%s-%s" % (time.strftime("%Y%m%d-%H%M%S"), os.urandom(4).hex())

    def list_sessions(self) -> List[Dict[str, Any]]:
        """Inventory of stored sessions, newest first. A corrupt file
        is skipped (logged), never fatal — listing must never break
        the dashboard. The legacy "main" file is listed when no
        new-style file for it exists yet."""
        paths: List[tuple] = []  # (file, session id the file must hold)
        seen = set()
        try:
            names = os.listdir(self.directory)
        except OSError:
            names = []
        for name in names:
            if name.startswith("text-session-") and name.endswith(".json"):
                full = os.path.abspath(os.path.join(self.directory, name))
                if full not in seen:
                    seen.add(full)
                    paths.append((full, name[len("text-session-"):-len(".json")]))
        main_abs = os.path.abspath(self._main_path)
        if main_abs not in seen:
            seen.add(main_abs)
            paths.append((main_abs, DEFAULT_SESSION_ID))
        if (
            self._legacy_path
            and os.path.abspath(self._legacy_path) not in seen
        ):
            legacy_abs = os.path.abspath(self._legacy_path)
            seen.add(legacy_abs)
            paths.append((legacy_abs, DEFAULT_SESSION_ID))
        out: List[Dict[str, Any]] = []
        for path, expected_id in paths:
            payload = self._read_payload(path)
            if payload is None:
                continue
            session_id = payload.get("sessionId")
            # A file may only claim the id its name promises — a
            # hand-edited file cannot impersonate another session.
            if session_id != expected_id or not is_valid_session_id(session_id):
                logger.warning("Text session file %s holds id %r; skipping", path, session_id)
                continue
            state = self._validate(payload, session_id)
            if state is None:
                continue
            compactor = state["compactor"]
            out.append(
                {
                    "sessionId": state["sessionId"],
                    "label": state["label"],
                    "createdAt": state["createdAt"],
                    "updatedAt": state["updatedAt"],
                    "messages": len(state["history"]),
                    "compactions": (
                        compactor.get("compactions")
                        if isinstance(compactor.get("compactions"), int)
                        else 0
                    ),
                    "hasSummary": bool(
                        isinstance(compactor.get("summary"), str)
                        and compactor.get("summary")
                    ),
                }
            )
        out.sort(key=lambda s: (s["updatedAt"] or 0), reverse=True)
        return out

    def session_exists(self, session_id: str) -> bool:
        """True when a loadable session file exists for the id."""
        path = self._file_for(session_id)
        if path is None:
            return False
        if os.path.isfile(path):
            return True
        if session_id == DEFAULT_SESSION_ID and self._legacy_path:
            return os.path.isfile(self._legacy_path)
        return False

    def rename_session(self, session_id: str, label: Optional[str]) -> bool:
        """Set (or clear, with None/empty) a session's display label.
        Never raises; False when the session does not exist or the id
        is invalid. History and checkpoint are preserved as-is."""
        state = self.load(session_id)
        if state is None:
            return False
        return self.save(
            history=state["history"],
            compactor=state["compactor"],
            session_id=session_id,
            label=label,
        )

    # -- maintenance ---------------------------------------------------
    def clear(self, session_id: str = DEFAULT_SESSION_ID) -> bool:
        """Delete the session file. Missing file counts as cleared;
        never raises. For "main" the legacy file goes too."""
        path = self._file_for(session_id)
        if path is None:
            return False
        ok = True
        for target in [path] + (
            [self._legacy_path]
            if session_id == DEFAULT_SESSION_ID and self._legacy_path
            else []
        ):
            try:
                os.unlink(target)
            except FileNotFoundError:
                pass
            except Exception:
                logger.warning("Text session clear failed", exc_info=True)
                ok = False
        return ok

    def delete_session(self, session_id: str) -> bool:
        """Alias for ``clear`` — removing a session from the inventory."""
        return self.clear(session_id)
