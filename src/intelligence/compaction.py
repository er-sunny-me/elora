"""Context compaction for Elora's text-mode conversation history.

Ported idea (Run 72, NEW MANDATE): OpenClaw's session compaction —
``docs/reference/session-management-compaction/compaction.md`` and
``src/agents/sessions/agent-session-compaction.ts`` in the local OpenClaw
clone (``~/workspace/agent-refs/openclaw``, MIT-licensed).

What OpenClaw does: when a session's estimated context reaches a threshold
(85% of the window, minus a reserve), it replaces the older conversation
with one checkpoint summary, keeps the recent messages verbatim, and fires
``session:compact:before`` / ``session:compact:after`` hook events. A failed
compaction never breaks the turn — if the request still fits, the turn
continues; the checkpoint carries a ``qualityDegraded`` marker when the
summary lost detail.

Elora's version, adapted to Elora's own architecture (from-scratch Python,
no OpenClaw code copied):

- The compacted thing is ``RosePcBackend._text_history`` — the rolling
  user/assistant history the Mercury (and Telegram) text path sends as
  ``prior_history``. Before this run it was silently truncated to the last
  8 messages: old turns just vanished, facts and decisions in them lost
  unless the consolidator happened to capture them into MEMORY.md.
- Token pressure is estimated with Elora's existing convention — 1 token
  per 4 chars (``memory_consolidator.py`` and ``multi_agent.py`` use the
  same ``len // 4`` estimate). Like OpenClaw's docs say, this is a
  reporting/trigger estimate, not a guarantee.
- The summary is produced by a caller-supplied ``summarizer`` (the app
  wires the session's own Mercury/Inception model — OpenClaw's rule that
  "compaction runs on the session's own model and account"). The module
  itself never calls a model, so it is fully testable offline.
- If the summarizer fails or returns nothing, compaction falls back to an
  extractive summary (first line of each dropped message, capped) and
  marks the checkpoint ``quality_degraded`` — the turn continues, exactly
  like OpenClaw's "fails and the request still fits" rule.
- The checkpoint is replayed as a plain user/assistant pair in front of
  the kept tail, so the provider always sees well-formed history
  (OpenClaw's replay-sanitising idea: never a dangling tool call or a
  bare summary the model has to guess at).
- At most one compaction per call, and the most recent exchange is never
  dropped — OpenClaw compacts "at most once per turn" and keeps recent
  messages intact.
"""

from __future__ import annotations

import logging
import time
from typing import Any, Callable, Dict, List, Optional

logger = logging.getLogger(__name__)

#: Elora's codebase-wide token estimate: 1 token per 4 chars
#: (``memory_consolidator.py`` / ``multi_agent.py`` use the same rule).
EST_CHARS_PER_TOKEN = 4

#: Default budget for (rolling summary + kept history) in estimated tokens.
#: ~32k chars of context — comfortably inside the Mercury model's window
#: while leaving room for the memory context and the reply.
DEFAULT_MAX_HISTORY_TOKENS = 8000

#: How many of the newest messages stay verbatim after a compaction
#: (2 full exchanges: user + assistant, twice).
DEFAULT_KEEP_RECENT_MESSAGES = 4

#: Hard cap on the checkpoint summary itself, in chars (~500 est. tokens).
DEFAULT_MAX_SUMMARY_CHARS = 2000

#: A single message longer than this is truncated inside the extractive
#: (degraded) fallback, so one huge turn cannot blow the summary budget.
_EXTRACTIVE_LINE_CHARS = 200


def estimate_tokens(text: str) -> int:
    """Estimated tokens for ``text`` — Elora's ``len // 4`` convention."""
    if not text:
        return 0
    return max(1, len(text) // EST_CHARS_PER_TOKEN)


def _message_tokens(message: Dict[str, str]) -> int:
    return estimate_tokens(str(message.get("content") or ""))


class TranscriptCompactor:
    """Rolling checkpoint compaction for a plain user/assistant history.

    ``history`` is a list of ``{"role": "user"|"assistant", "content": str}``
    dicts, oldest first — the shape ``RosePcBackend._text_history`` and
    ``InceptionClient.run_task(prior_history=...)`` already use.
    """

    def __init__(
        self,
        max_history_tokens: int = DEFAULT_MAX_HISTORY_TOKENS,
        keep_recent_messages: int = DEFAULT_KEEP_RECENT_MESSAGES,
        max_summary_chars: int = DEFAULT_MAX_SUMMARY_CHARS,
    ) -> None:
        if max_history_tokens <= 0:
            raise ValueError("max_history_tokens must be positive")
        if keep_recent_messages < 2:
            raise ValueError("keep_recent_messages must keep at least one exchange")
        if max_summary_chars <= 0:
            raise ValueError("max_summary_chars must be positive")
        self.max_history_tokens = max_history_tokens
        self.keep_recent_messages = keep_recent_messages
        self.max_summary_chars = max_summary_chars
        self._summary: str = ""
        self._compactions: int = 0
        self._quality_degraded: bool = False
        self._tokens_saved_total: int = 0
        self._last_compacted_at: Optional[float] = None

    # -- state ---------------------------------------------------------
    @property
    def summary(self) -> str:
        return self._summary

    @property
    def compactions(self) -> int:
        return self._compactions

    @property
    def quality_degraded(self) -> bool:
        """True when the current checkpoint came from the extractive
        fallback (summarizer failed) — details may be lost, like
        OpenClaw's ``qualityDegraded`` marker."""
        return self._quality_degraded

    def get_stats(self) -> Dict[str, Any]:
        return {
            "compactions": self._compactions,
            "qualityDegraded": self._quality_degraded,
            "summaryChars": len(self._summary),
            "summaryTokens": estimate_tokens(self._summary),
            "tokensSavedTotal": self._tokens_saved_total,
            "lastCompactedAt": self._last_compacted_at,
        }

    # -- persistence (Run 73, OpenClaw session store) ------------------
    def export_state(self) -> Dict[str, Any]:
        """Everything a restart needs to rebuild this checkpoint:
        the summary plus its counters. This is what
        ``TextSessionStore`` persists next to the history."""
        return {
            "summary": self._summary,
            "compactions": self._compactions,
            "qualityDegraded": self._quality_degraded,
            "tokensSavedTotal": self._tokens_saved_total,
            "lastCompactedAt": self._last_compacted_at,
        }

    def restore_state(self, state: Dict[str, Any]) -> None:
        """Restore a checkpoint exported by ``export_state``. Tolerant
        by design: a partial or mistyped dict restores what it can and
        leaves the rest at defaults — a bad session file must never
        break boot. Never raises."""
        if not isinstance(state, dict):
            return
        try:
            summary = state.get("summary")
            if isinstance(summary, str):
                self._summary = summary[: self.max_summary_chars]
            compactions = state.get("compactions")
            if isinstance(compactions, (int, float)) and compactions >= 0:
                self._compactions = int(compactions)
            degraded = state.get("qualityDegraded")
            if isinstance(degraded, bool):
                self._quality_degraded = degraded
            saved = state.get("tokensSavedTotal")
            if isinstance(saved, (int, float)) and saved >= 0:
                self._tokens_saved_total = int(saved)
            last = state.get("lastCompactedAt")
            if isinstance(last, (int, float)) and last > 0:
                self._last_compacted_at = float(last)
        except Exception:
            logger.warning("Compactor state restore failed; keeping defaults", exc_info=True)

    # -- pressure ------------------------------------------------------
    def history_tokens(self, history: List[Dict[str, str]]) -> int:
        """Estimated tokens of the rolling summary plus ``history``."""
        total = estimate_tokens(self._summary)
        for message in history:
            total += _message_tokens(message)
        return total

    def needs_compaction(self, history: List[Dict[str, str]]) -> bool:
        """True when the history (plus summary) is over budget AND there
        is anything old enough to compact — the recent window alone never
        triggers a compaction."""
        if len(history) <= self.keep_recent_messages:
            return False
        return self.history_tokens(history) >= self.max_history_tokens

    # -- compaction ----------------------------------------------------
    def compact(
        self,
        history: List[Dict[str, str]],
        summarizer: Callable[[str, List[Dict[str, str]]], str],
    ) -> Dict[str, Any]:
        """Compact ``history`` in place of the caller: returns an outcome
        dict and keeps the returned history (``outcome["history"]``).

        Never raises: a failing summarizer falls back to the extractive
        summary and marks the checkpoint degraded, so the chat turn that
        triggered the compaction always continues.
        """
        kept = list(history[-self.keep_recent_messages:]) if history else []
        dropped = list(history[: len(history) - len(kept)]) if history else []
        tokens_before = self.history_tokens(history)

        if not dropped:
            return self._outcome(False, history, tokens_before, "nothing-to-compact")

        new_summary = ""
        degraded = False
        try:
            new_summary = (summarizer(self._summary, dropped) or "").strip()
        except Exception:
            new_summary = ""
        if not new_summary:
            new_summary = self._extractive_summary(dropped)
            degraded = True
        new_summary = new_summary[: self.max_summary_chars].strip()
        if not new_summary:
            # Even the fallback produced nothing (e.g. empty contents):
            # keep the old summary, keep the tail, do not count this as a
            # compaction — dropping turns for no checkpoint would be loss.
            return self._outcome(False, history, tokens_before, "empty-summary")

        self._summary = new_summary
        self._quality_degraded = degraded
        self._compactions += 1
        self._last_compacted_at = time.time()
        tokens_after = self.history_tokens(kept)
        self._tokens_saved_total += max(0, tokens_before - tokens_after)
        outcome = self._outcome(
            True, kept, tokens_before, "degraded" if degraded else "summarized",
            dropped_count=len(dropped),
        )
        outcome["tokensAfter"] = tokens_after
        outcome["tokensSaved"] = max(0, tokens_before - tokens_after)
        return outcome

    def _outcome(
        self,
        compacted: bool,
        history: List[Dict[str, str]],
        tokens_before: int,
        reason: str,
        dropped_count: int = 0,
    ) -> Dict[str, Any]:
        return {
            "compacted": compacted,
            "history": list(history),
            "summary": self._summary,
            "tokensBefore": tokens_before,
            "tokensAfter": self.history_tokens(history),
            "tokensSaved": 0,
            "droppedMessages": dropped_count,
            "keptMessages": len(history),
            "qualityDegraded": self._quality_degraded,
            "reason": reason,
        }

    def _extractive_summary(self, dropped: List[Dict[str, str]]) -> str:
        """Degraded fallback: first line of each dropped message, capped.
        Loses detail by design — the ``qualityDegraded`` flag says so."""
        lines: List[str] = []
        budget = self.max_summary_chars
        for message in dropped:
            role = "User" if message.get("role") == "user" else "Rose"
            content = str(message.get("content") or "").strip().splitlines()
            first = (content[0].strip() if content else "")[:_EXTRACTIVE_LINE_CHARS]
            if not first:
                continue
            line = f"{role}: {first}"
            if sum(len(x) + 1 for x in lines) + len(line) > budget:
                break
            lines.append(line)
        if not lines:
            return ""
        return (
            "[Degraded compaction — summary was built from first lines only, "
            "details may be lost]\n" + "\n".join(lines)
        )

    # -- replay --------------------------------------------------------
    def replay_messages(self, history: List[Dict[str, str]]) -> List[Dict[str, str]]:
        """History to send as ``prior_history``: the checkpoint (if any)
        as a plain user/assistant pair, then the kept tail verbatim."""
        if not self._summary:
            return list(history)
        return [
            {
                "role": "user",
                "content": (
                    "[Earlier conversation — summary. Keep using these "
                    "facts, decisions and open tasks:]\n" + self._summary
                ),
            },
            {
                "role": "assistant",
                "content": "Understood — I'll continue with that earlier context in mind.",
            },
        ] + list(history)
