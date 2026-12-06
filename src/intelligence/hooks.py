"""Lifecycle hooks for Elora — OpenClaw's internal hooks system, in Elora's
own Python architecture (Run 71, NEW MANDATE #2).

**Source + credit.** The design comes from OpenClaw's internal hooks
(``docs/automation/hooks.md`` in the local clone
``~/workspace/agent-refs/openclaw`` — HOOK.md + handler, events such as
``message:received`` and session lifecycle events, handlers run
sequentially, family listeners first then exact listeners in registration
order, a throwing handler is caught and logged and later handlers still
run, workspace hooks require explicit opt-in, bundled hooks do not, and
the three checks — requirements satisfied / enabled by config / loaded —
are kept separate). OpenClaw is MIT-licensed; this is a from-scratch
Python implementation of the documented behaviour, not a copy of its
TypeScript — the adaptation decisions are Elora's own and are marked
below.

**What a hook is here.** A folder with a ``HOOK.md``: YAML frontmatter
(``name``, ``description``, ``events`` — a list of event names and/or
family patterns such as ``session:*`` — optional ``enabled`` and
``metadata.openclaw`` gating, parsed by the same frontmatter parser Run 70
built for skills) plus a ``hook.py`` defining ``handle(event, payload)``
or ``handle(event, payload, context)``. A hook can also be registered
in-process with :meth:`HookRegistry.register` (no files involved).

**Events Elora fires (this run wires these four + wake):**

* ``session:start`` / ``session:end`` — a voice session starts / ends.
  Payload: ``{"mode": "voice", "owner": "dashboard" | "pc-audio"}``.
* ``message:received`` — a text message arrived (any mode: live, Mercury,
  provider). Payload: ``{"text": ..., "mode": ...}``.
* ``message:replied`` — a text task produced a reply (Mercury / provider
  paths only — a live-session reply arrives as a transcript stream, not
  one reply, so no event fires there). Payload: ``{"reply": ..., "mode": ...}``.
* ``session:new`` — a fresh text session started (``/new``, Run 76;
  automatic daily/idle rollover, Run 77, adds ``resetReason``).
  Payload: ``{"sessionId": ..., "previousSessionId": ...}``.
* ``session:compact:before`` / ``session:compact:after`` — text history
  compaction ran (Run 72). Payloads carry token/message counts.
* ``wake:detected`` — the wake word fired. Payload: ``{"trigger": ...,
  "source": "pc-mic" | "browser"}``.

Payloads carry message text because a hook may need it (auto-reply,
logging, routing). That text is private: **a hook must never log a
message body, a whole config object, or a credential** — the bundled
``session-logger`` records only event names, modes, and text *lengths*.
Keep only the minimum the side effect needs.

**Elora's own adaptations (where this differs from OpenClaw on purpose):**

* Handlers are plain Python callables, not JS/TS modules run in a
  Gateway process — same trust model (a hook is trusted code, review it
  before enabling, especially from a workspace), same shape.
* Each handler gets a shallow copy of the payload, so one handler cannot
  mutate what the next one sees. A hook subscribed to both a family
  pattern and the exact event runs once per dispatch (family group wins).
* Dispatch is synchronous, in the dispatching thread, and the registry
  never raises out of :meth:`dispatch` — a failing handler is recorded
  and the rest still run. The backend wraps dispatch in one more
  try/except, so a hook can never break a session (OpenClaw's "a failed
  flush does not discard history" discipline, applied to hooks).
  :meth:`dispatch_async` (Run 74) is the bounded fire-and-forget
  alternative for events where the caller must not wait: jobs run on a
  small daemon worker pool, the queue is bounded and full queues drop
  (with a log line) instead of blocking, and a per-job timeout only
  *logs* — it never cancels the handler, because a Python thread cannot
  be killed safely (OpenClaw's docs say the same: no general handler
  timeout or cancellation signal). Use it for after-the-fact events
  such as ``message:replied``; keep ordering-sensitive events
  (``session:compact:before/after``) on synchronous dispatch.
* Handlers that take a third argument receive a ``context`` dict —
  currently ``{"log_dir": ...}`` when the registry was built with one —
  so a file-writing hook never has to guess where logs live.
* Gating reuses the skills module's ``metadata.openclaw`` check
  (``os`` hard filter, ``requires.bins`` / ``requires.env``,
  ``always: true`` bypasses requires, never the OS filter). A hook that
  fails gating stays in the inventory (visible, listed) but never runs:
  OpenClaw's inventory / readiness / visibility split.
* Discovery depth is 6 levels under a root, hidden directories and
  ``node_modules`` are skipped, and an invalid file never stops its
  siblings loading — the OpenClaw rules, verbatim in behaviour.
"""
import inspect
import logging
import os
import queue
import re
import sys
import threading
import time
import types
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from src.intelligence.skills import _check_eligibility, parse_frontmatter

logger = logging.getLogger(__name__)

#: Discovery never walks deeper than this below a hook root (OpenClaw rule).
_MAX_DISCOVERY_DEPTH = 6
#: A HOOK.md / hook.py larger than this is rejected, not truncated
#: (same cap as skills, OpenClaw's 256 KiB skills_read rule).
_MAX_HOOK_BYTES = 256 * 1024
#: A hook name is a lowercase slug, at most this long.
_MAX_NAME_LEN = 64
#: OpenClaw's fire-and-forget defaults (``src/hooks/fire-and-forget.ts``):
#: 16 hooks at once, 256 queued, a 2s timeout that only logs.
_DEFAULT_ASYNC_CONCURRENCY = 16
_DEFAULT_ASYNC_QUEUE = 256
_DEFAULT_ASYNC_TIMEOUT_MS = 2_000
#: A JS timer cannot be longer than this (OpenClaw's
#: ``resolveTimerTimeoutMs`` caps oversized timeouts at the same bound).
_MAX_ASYNC_TIMEOUT_MS = 2**31 - 1
_NAME_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
#: An event name: lowercase segments joined by ":", or the "*" wildcard.
#: A subscription pattern may use "*" as a whole segment (``session:*``).
_EVENT_RE = re.compile(r"^[a-z][a-z0-9]*(?::[a-z0-9]+)*$")
_PATTERN_RE = re.compile(r"^(\*|[a-z][a-z0-9]*(?::(?:[a-z0-9]+|\*))*)$")

#: Events Elora itself fires. A hook may subscribe to any of these, to a
#: family pattern (``session:*``), or to ``*``. Unknown event names in a
#: subscription are rejected at load time so a typo never silently
#: subscribes to nothing.
KNOWN_EVENTS = frozenset(
    {
        "session:start",
        "session:end",
        "session:new",
        "session:compact:before",
        "session:compact:after",
        "message:received",
        "message:replied",
        "wake:detected",
        # Cron job lifecycle (Run 85, OpenClaw has no cron hook events —
        # its cron failures go to failure alerts and webhooks instead;
        # Elora's scheduler fires these so hooks can observe them):
        # a due job fired, was skipped outside its active-hours window,
        # was queued for a retry, or failed for good.
        "cron:job:triggered",
        "cron:job:skipped",
        "cron:job:retry",
        "cron:job:failed",
        # Cron job CRUD (Run 86, same story — OpenClaw's mutations go
        # through its cron service with a mutation-completion guard and
        # config revisions, never to a hook; Elora's store fires these
        # so hooks can observe a job being created, enabled/disabled,
        # or deleted):
        "cron:job:created",
        "cron:job:updated",
        "cron:job:deleted",
        # Cron job outcome (Run 87, same story — OpenClaw routes run
        # outcomes to failure alerts and finished notifications, never
        # to a hook; Elora's app record point fires this so hooks can
        # observe what a fired job REALLY did — ``triggered`` only
        # says it fired, ``completed`` says whether the handoff
        # succeeded, with the outcome label):
        "cron:job:completed",
    }
)


def _resolve_timeout_ms(value: Any, default: int) -> int:
    """An async timeout in milliseconds: a positive int, capped at the
    JS-timer bound (OpenClaw's ``resolveTimerTimeoutMs`` behaviour).
    Anything else (None, a bool, a string, zero or negative) falls back
    to ``default`` instead of raising — a bad timeout must never stop a
    dispatch."""
    if isinstance(value, bool) or not isinstance(value, int):
        return default
    if value <= 0:
        return default
    return min(value, _MAX_ASYNC_TIMEOUT_MS)


def _resolve_positive_int(value: Any, default: int) -> int:
    """A registry bound (concurrency / queue depth): a positive int, or
    the default when the caller passed something unusable."""
    if isinstance(value, bool) or not isinstance(value, int):
        return default
    return value if value > 0 else default


def _as_bool(value: Any, default: bool = True) -> bool:
    """Frontmatter booleans: real bools pass through, "true"/"false"
    strings parse, anything else falls back to ``default``."""
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        low = value.strip().lower()
        if low in ("true", "yes", "on"):
            return True
        if low in ("false", "no", "off"):
            return False
    return default


def _as_str_list(value: Any) -> List[str]:
    """A frontmatter value as a list of strings (scalar -> one item)."""
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    if isinstance(value, (list, tuple)):
        return [str(v) for v in value]
    return [str(value)]


def _pattern_matches(pattern: str, event: str) -> bool:
    """Does a subscription pattern (exact name, ``session:*``, ``*``)
    match this event?"""
    if pattern == "*":
        return True
    if pattern == event:
        return True
    if pattern.endswith(":*"):
        return event.startswith(pattern[:-1])
    return False


def _is_family(pattern: str) -> bool:
    """A pattern is a family subscription when it contains a wildcard."""
    return "*" in pattern


def _validate_events(raw: Any) -> Tuple[List[str], str]:
    """Validate a frontmatter ``events`` value. Returns (events, error);
    ``error`` is "" on success."""
    events = _as_str_list(raw)
    if not events:
        return [], "missing or empty 'events' in frontmatter"
    seen = set()
    for ev in events:
        ev = ev.strip()
        if not _PATTERN_RE.match(ev):
            return [], f"invalid event pattern {ev!r}"
        if ev != "*" and not _is_family(ev) and ev not in KNOWN_EVENTS:
            return [], f"unknown event {ev!r} (known: {sorted(KNOWN_EVENTS)})"
        if _is_family(ev):
            # A family pattern must cover at least one known event, or it
            # subscribes to nothing and the typo hides.
            prefix = ev[:-1] if ev.endswith(":*") else ""
            if not any(e.startswith(prefix) for e in KNOWN_EVENTS):
                return [], f"event pattern {ev!r} matches no known event"
        if ev in seen:
            return [], f"duplicate event {ev!r}"
        seen.add(ev)
    return events, ""


# ---------------------------------------------------------------------------
# Hook record
# ---------------------------------------------------------------------------


@dataclass
class Hook:
    """One loaded hook: its identity, its subscription, its handler."""

    name: str
    description: str
    events: Tuple[str, ...]
    source: str
    handler: Optional[Callable[..., Any]] = None
    hook_dir: str = ""
    path: str = ""
    enabled: bool = True
    eligible: bool = True
    ineligible_reason: str = ""
    metadata: Dict[str, Any] = field(default_factory=dict)
    #: 2 -> handle(event, payload); 3 -> handle(event, payload, context).
    arity: int = 2

    def matches(self, event: str) -> bool:
        return any(_pattern_matches(p, event) for p in self.events)

    def is_family_match(self, event: str) -> bool:
        """Matched via a family pattern (runs in the family group)."""
        return any(_is_family(p) and _pattern_matches(p, event) for p in self.events)

    def summary(self) -> Dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "events": list(self.events),
            "source": self.source,
            "enabled": self.enabled,
            "eligible": self.eligible,
            "ineligibleReason": self.ineligible_reason,
            "handler": "file" if self.hook_dir else "code",
        }


# ---------------------------------------------------------------------------
# Registry
# ---------------------------------------------------------------------------


def _default_hook_dirs() -> List[str]:
    """The bundled hooks directory (``<repo>/hooks``), when it exists."""
    root = Path(__file__).resolve().parents[2]
    bundled = root / "hooks"
    return [str(bundled)] if bundled.is_dir() else []


class HookRegistry:
    """Discovers HOOK.md + hook.py folders under ordered roots and
    dispatches Elora lifecycle events to them.

    Roots are precedence-ordered, first = highest (bundled ``hooks/``
    first when it is passed first — the same table as skills, with
    workspace roots after it). A name claimed in two roots keeps the
    first root's copy; the collision is recorded, not hidden. Discovery
    is explicit — call :meth:`discover` (or :meth:`refresh`) before
    dispatching; the constructor only remembers the roots so a registry
    built for tests never touches the disk by accident.

    Workspace hooks require explicit opt-in (the OpenClaw rule): a hook
    from a non-bundled root loads only when its name is in
    ``workspace_opt_in``. Bundled hooks load without it.
    """

    def __init__(
        self,
        dirs: Optional[List[str]] = None,
        *,
        log_dir: Optional[str] = None,
        workspace_opt_in: Optional[List[str]] = None,
        max_async_concurrency: int = _DEFAULT_ASYNC_CONCURRENCY,
        max_async_queue: int = _DEFAULT_ASYNC_QUEUE,
        async_timeout_ms: int = _DEFAULT_ASYNC_TIMEOUT_MS,
    ):
        self.dirs: List[str] = list(dirs) if dirs is not None else _default_hook_dirs()
        self.log_dir: Optional[str] = log_dir
        self.workspace_opt_in: frozenset = frozenset(workspace_opt_in or [])
        #: Bounded fire-and-forget bounds (Run 74, OpenClaw defaults).
        self.max_async_concurrency = _resolve_positive_int(
            max_async_concurrency, _DEFAULT_ASYNC_CONCURRENCY
        )
        self.max_async_queue = _resolve_positive_int(max_async_queue, _DEFAULT_ASYNC_QUEUE)
        self.async_timeout_ms = _resolve_timeout_ms(async_timeout_ms, _DEFAULT_ASYNC_TIMEOUT_MS)
        #: dispatch counters (stats, not a log of payloads).
        self.stats: Dict[str, int] = {
            "dispatches": 0,
            "handlerCalls": 0,
            "handlerErrors": 0,
            "asyncDispatches": 0,
            "asyncQueued": 0,
            "asyncDropped": 0,
            "asyncTimeouts": 0,
            "asyncHandlerErrors": 0,
        }
        #: Fire-and-forget worker state (Run 74). ``_ff_inflight`` counts
        #: jobs accepted but not yet finished — incremented before the
        #: job is enqueued (a worker may pick it up at once), decremented
        #: when the worker finishes it, so :meth:`wait_async` can never
        #: observe a half-enqueued job as "done".
        self._ff_queue: "queue.Queue[Tuple[Hook, str, Dict[str, Any], Dict[str, Any], int]]" = (
            queue.Queue(maxsize=self.max_async_queue)
        )
        self._ff_lock = threading.Lock()
        self._ff_drained = threading.Condition(self._ff_lock)
        self._ff_inflight = 0
        self._ff_workers_started = False
        self.hooks: Dict[str, Hook] = {}
        #: directory name -> reason, for files that failed to load.
        self.errors: Dict[str, str] = {}
        #: (name, winning source, losing source) for same-name collisions.
        self.collisions: List[Tuple[str, str, str]] = []
        #: (name, source, reason) for workspace hooks skipped for opt-in.
        self.skipped: List[Tuple[str, str, str]] = []
        #: roots that did not exist at discovery time (not an error).
        self.missing_dirs: List[str] = []
        self._discovered = False
        self._load_seq = 0

    # ---- discovery ----

    def discover(self) -> "HookRegistry":
        """(Re)scan every root. Returns self, so callers can chain."""
        self.hooks = {}
        self.errors = {}
        self.collisions = []
        self.skipped = []
        self.missing_dirs = []
        bundled = {str(Path(b).resolve()) for b in _default_hook_dirs()}
        for root in self.dirs:
            root_path = Path(root)
            if not root_path.is_dir():
                self.missing_dirs.append(root)
                continue
            is_bundled = str(root_path.resolve()) in bundled
            source = "bundled" if is_bundled else root
            for dirpath, dirnames, filenames in os.walk(root_path):
                rel = Path(dirpath).relative_to(root_path)
                depth = 0 if str(rel) == "." else len(rel.parts)
                if depth > _MAX_DISCOVERY_DEPTH:
                    dirnames[:] = []
                    continue
                dirnames[:] = [d for d in dirnames if not d.startswith(".") and d != "node_modules"]
                if "HOOK.md" not in filenames:
                    continue
                # Finding HOOK.md ends traversal below this directory
                # (OpenClaw's grouped-discovery rule, same as skills).
                dirnames[:] = []
                self._load_one(Path(dirpath), source, is_bundled)
        self._discovered = True
        return self

    def refresh(self) -> "HookRegistry":
        """Re-discover (a changed file replaces its facts; an unchanged
        one keeps them)."""
        return self.discover()

    def _load_one(self, folder: Path, source: str, is_bundled: bool) -> None:
        """Parse one HOOK.md + hook.py into the registry, or record why
        it failed. Errors are keyed by directory name (a stable file
        identifier — the Run 70 lesson)."""
        label = folder.name
        hook_md = folder / "HOOK.md"
        try:
            raw = hook_md.read_bytes()
        except OSError as e:
            self.errors[label] = f"unreadable: {e}"
            return
        if len(raw) > _MAX_HOOK_BYTES:
            self.errors[label] = f"HOOK.md is {len(raw)} bytes (max {_MAX_HOOK_BYTES})"
            return
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            self.errors[label] = "HOOK.md is not valid UTF-8"
            return
        try:
            frontmatter, _body = parse_frontmatter(text)
        except ValueError as e:
            self.errors[label] = f"invalid frontmatter: {e}"
            return
        name = frontmatter.get("name")
        if name is None or (isinstance(name, str) and not name.strip()):
            name = folder.name
        if not isinstance(name, str) or not _NAME_RE.match(name) or len(name) > _MAX_NAME_LEN:
            self.errors[label] = f"invalid hook name {name!r}"
            return
        description = frontmatter.get("description")
        if not isinstance(description, str) or not description.strip():
            self.errors[label] = "missing or empty 'description' in frontmatter"
            return
        events, err = _validate_events(frontmatter.get("events"))
        if err:
            self.errors[label] = err
            return
        metadata = frontmatter.get("metadata")
        if metadata is not None and not isinstance(metadata, dict):
            self.errors[label] = "'metadata' must be a mapping"
            return
        if not is_bundled and name not in self.workspace_opt_in:
            # OpenClaw rule: workspace hooks need explicit opt-in. This
            # is a skip, not an error — the hook is untrusted until X
            # opts it in by name.
            self.skipped.append((name, source, "workspace hook needs opt-in"))
            return
        hook_py = folder / "hook.py"
        if not hook_py.is_file():
            self.errors[label] = "missing hook.py next to HOOK.md"
            return
        try:
            handler, arity = self._import_handler(hook_py, name)
        except Exception as e:  # noqa: BLE001 — import faults are data here
            self.errors[label] = f"hook.py failed to load: {type(e).__name__}: {e}"
            return
        eligible, reason = _check_eligibility({"metadata": metadata or {}})
        hook = Hook(
            name=name,
            description=description.strip(),
            events=tuple(events),
            source=source,
            handler=handler,
            hook_dir=str(folder),
            path=str(hook_md),
            enabled=_as_bool(frontmatter.get("enabled", True)),
            eligible=eligible,
            ineligible_reason=reason,
            metadata=metadata if isinstance(metadata, dict) else {},
            arity=arity,
        )
        if name in self.hooks:
            self.collisions.append((name, self.hooks[name].source, source))
            return
        self.hooks[name] = hook

    def _import_handler(self, hook_py: Path, name: str) -> Tuple[Callable[..., Any], int]:
        """Import ``hook.py`` as its own module and return
        (handle, arity). The module name is unique per load so a
        refresh never reuses a stale module object — and the source is
        compiled + exec'd directly (never via the import system's
        bytecode cache, which can serve a stale ``.pyc`` when a hook is
        rewritten within the same second at the same byte size)."""
        self._load_seq += 1
        module_name = f"elora_hook_{name.replace('-', '_')}_{self._load_seq}"
        try:
            source = hook_py.read_bytes()
        except OSError as e:
            raise ImportError(f"cannot read {hook_py}: {e}")
        try:
            code = compile(source.decode("utf-8"), str(hook_py), "exec")
        except (UnicodeDecodeError, SyntaxError) as e:
            raise ImportError(f"cannot compile {hook_py}: {e}")
        module = types.ModuleType(module_name)
        module.__file__ = str(hook_py)
        sys.modules[module_name] = module
        try:
            exec(code, module.__dict__)
        except Exception:
            sys.modules.pop(module_name, None)
            raise
        handle = getattr(module, "handle", None)
        if not callable(handle):
            sys.modules.pop(module_name, None)
            raise AttributeError("hook.py must define a callable handle(event, payload[, context])")
        try:
            params = list(inspect.signature(handle).parameters.values())
        except (TypeError, ValueError):
            raise AttributeError("handle() signature is not inspectable")
        positional = [
            p
            for p in params
            if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
        ]
        has_varargs = any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in params)
        if has_varargs:
            arity = 3
        elif len(positional) == 2:
            arity = 2
        elif len(positional) == 3:
            arity = 3
        else:
            sys.modules.pop(module_name, None)
            raise AttributeError(
                f"handle() must take 2 or 3 positional arguments, got {len(positional)}"
            )
        return handle, arity

    # ---- in-process registration ----

    def register(
        self,
        name: str,
        events: List[str],
        handler: Callable[..., Any],
        *,
        description: str = "",
        source: str = "code",
    ) -> Hook:
        """Register an in-process handler (tests, or a hook built into
        Elora itself). Raises ValueError on a bad name, bad events, or a
        non-callable handler; replaces a same-name hook from the same
        source, records a collision otherwise."""
        if not isinstance(name, str) or not _NAME_RE.match(name) or len(name) > _MAX_NAME_LEN:
            raise ValueError(f"invalid hook name {name!r}")
        parsed, err = _validate_events(events)
        if err:
            raise ValueError(err)
        if not callable(handler):
            raise ValueError("handler must be callable")
        try:
            params = list(inspect.signature(handler).parameters.values())
        except (TypeError, ValueError):
            raise ValueError("handler signature is not inspectable")
        positional = [
            p
            for p in params
            if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
        ]
        has_varargs = any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in params)
        arity = 3 if has_varargs else len(positional)
        if arity not in (2, 3):
            raise ValueError(f"handler must take 2 or 3 positional arguments, got {arity}")
        hook = Hook(
            name=name,
            description=description or name,
            events=tuple(parsed),
            source=source,
            handler=handler,
            enabled=True,
            eligible=True,
            arity=arity,
        )
        if name in self.hooks and self.hooks[name].source != source:
            self.collisions.append((name, self.hooks[name].source, source))
            return self.hooks[name]
        self.hooks[name] = hook
        return hook

    def unregister(self, name: str) -> bool:
        """Remove a hook by name. Returns False when there was none."""
        return self.hooks.pop(name, None) is not None

    # ---- enable / disable / list ----

    def enable(self, name: str) -> bool:
        hook = self.hooks.get(name)
        if hook is None:
            return False
        hook.enabled = True
        return True

    def disable(self, name: str) -> bool:
        hook = self.hooks.get(name)
        if hook is None:
            return False
        hook.enabled = False
        return True

    def list(self, include_disabled: bool = True, include_ineligible: bool = True) -> List[Dict[str, Any]]:
        """All hooks as summaries, name-sorted. Disabled and ineligible
        ones are listed (inventory) unless the caller asks only for
        runnable ones — OpenClaw's inventory / readiness split."""
        out = []
        for hook in sorted(self.hooks.values(), key=lambda h: h.name):
            if not include_disabled and not hook.enabled:
                continue
            if not include_ineligible and not hook.eligible:
                continue
            out.append(hook.summary())
        return out

    def get_stats(self) -> Dict[str, Any]:
        return {
            "hooks": len(self.hooks),
            "enabled": sum(1 for h in self.hooks.values() if h.enabled),
            "eligible": sum(1 for h in self.hooks.values() if h.eligible),
            "errors": dict(self.errors),
            "collisions": [list(c) for c in self.collisions],
            "skipped": [list(s) for s in self.skipped],
            "missingDirs": list(self.missing_dirs),
            "dispatches": self.stats["dispatches"],
            "handlerCalls": self.stats["handlerCalls"],
            "handlerErrors": self.stats["handlerErrors"],
            "asyncDispatches": self.stats["asyncDispatches"],
            "asyncQueued": self.stats["asyncQueued"],
            "asyncDropped": self.stats["asyncDropped"],
            "asyncTimeouts": self.stats["asyncTimeouts"],
            "asyncHandlerErrors": self.stats["asyncHandlerErrors"],
        }

    # ---- matching (shared by sync and async dispatch) ----

    def _matching_hooks(self, event: str) -> Tuple[List[Hook], List[Hook]]:
        """Matching hooks for ``event``: (family listeners, exact
        listeners), each in registration order. Disabled, ineligible, or
        handler-less hooks never match."""
        family: List[Hook] = []
        exact: List[Hook] = []
        for hook in self.hooks.values():
            if not hook.enabled or not hook.eligible or hook.handler is None:
                continue
            if not hook.matches(event):
                continue
            if hook.is_family_match(event):
                family.append(hook)
            else:
                exact.append(hook)
        return family, exact

    # ---- dispatch ----

    def dispatch(
        self, event: str, payload: Optional[Dict[str, Any]] = None, *, context: Optional[Dict[str, Any]] = None
    ) -> Dict[str, Any]:
        """Fire ``event`` at every matching hook, family listeners
        first, then exact listeners, registration order within each
        group (the OpenClaw order). A hook matching both ways runs
        once, in the family group.

        Never raises: a throwing handler is recorded (and logged) and
        the rest still run. Each handler gets a shallow copy of the
        payload, so one handler cannot rewrite what the next one sees.
        Disabled or ineligible hooks never run.
        """
        if not isinstance(event, str) or not event:
            raise ValueError("event must be a non-empty string")
        data = dict(payload or {})
        ctx: Dict[str, Any] = {}
        if self.log_dir:
            ctx["log_dir"] = self.log_dir
        if context:
            ctx.update(context)
        self.stats["dispatches"] += 1
        family, exact = self._matching_hooks(event)
        results: List[Dict[str, Any]] = []
        for hook in family + exact:
            self.stats["handlerCalls"] += 1
            entry: Dict[str, Any] = {"hook": hook.name, "ok": True, "result": None, "error": None}
            try:
                if hook.arity == 3:
                    entry["result"] = hook.handler(event, dict(data), dict(ctx))
                else:
                    entry["result"] = hook.handler(event, dict(data))
            except Exception as e:  # noqa: BLE001 — a hook fault is data
                self.stats["handlerErrors"] += 1
                entry["ok"] = False
                entry["error"] = f"{type(e).__name__}: {e}"
                logger.exception("Hook %s failed on event %s", hook.name, event)
            results.append(entry)
        return {"event": event, "handled": len(results), "results": results}

    # ---- bounded fire-and-forget dispatch (Run 74) ----

    def dispatch_async(
        self,
        event: str,
        payload: Optional[Dict[str, Any]] = None,
        *,
        context: Optional[Dict[str, Any]] = None,
        timeout_ms: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Fire ``event`` at every matching hook **without waiting** —
        OpenClaw's ``fireAndForgetBoundedHook`` (``src/hooks/
        fire-and-forget.ts``), in Elora's own Python shape.

        Each matching hook becomes one job on a bounded queue, run by a
        small pool of daemon worker threads (``max_async_concurrency``,
        default 16). When the queue is full the job is *dropped* and
        logged (``"hook <name>: queue full; dropping hook"``) instead of
        blocking the caller — a slow hook can delay a log line, never a
        session or a reply. A per-job watchdog logs ``"hook <name>:
        timed out after <ms>ms"`` when the handler overruns
        ``timeout_ms`` (default the registry's ``async_timeout_ms``,
        2000ms); the timeout is informational only — the handler keeps
        running on its thread, and if it later raises, the error is
        counted but not logged twice (OpenClaw's rule). Jobs run in
        enqueue order only while one worker is free at a time, so
        strict family-before-exact ordering is a property of
        :meth:`dispatch`, not of this method.

        Never raises for a hook fault (a bad event name or payload still
        raises ValueError, exactly like :meth:`dispatch`). Returns
        ``{"event", "queued", "dropped", "accepted"}`` — ``accepted`` is
        False when any job was dropped.
        """
        if not isinstance(event, str) or not event:
            raise ValueError("event must be a non-empty string")
        data = dict(payload or {})
        ctx: Dict[str, Any] = {}
        if self.log_dir:
            ctx["log_dir"] = self.log_dir
        if context:
            ctx.update(context)
        timeout = (
            self.async_timeout_ms
            if timeout_ms is None
            else _resolve_timeout_ms(timeout_ms, self.async_timeout_ms)
        )
        self.stats["asyncDispatches"] += 1
        family, exact = self._matching_hooks(event)
        self._ensure_ff_workers()
        queued = 0
        dropped = 0
        for hook in family + exact:
            job = (hook, event, dict(data), dict(ctx), timeout)
            with self._ff_lock:
                self._ff_inflight += 1
            try:
                self._ff_queue.put_nowait(job)
            except queue.Full:
                with self._ff_lock:
                    self._ff_inflight -= 1
                    self.stats["asyncDropped"] += 1
                dropped += 1
                logger.warning("hook %s: queue full; dropping hook", hook.name)
                continue
            with self._ff_lock:
                self.stats["asyncQueued"] += 1
            queued += 1
        return {"event": event, "queued": queued, "dropped": dropped, "accepted": dropped == 0}

    def wait_async(self, timeout: Optional[float] = None) -> bool:
        """Block until every accepted async job has finished (queue
        drained and no worker still running one). Returns True when
        drained, False when ``timeout`` seconds ran out first. A
        registry with no async jobs returns True at once."""
        deadline = None if timeout is None else time.monotonic() + timeout
        with self._ff_drained:
            while self._ff_inflight > 0:
                if deadline is None:
                    self._ff_drained.wait()
                else:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        return False
                    self._ff_drained.wait(timeout=remaining)
            return True

    def _ensure_ff_workers(self) -> None:
        """Start the daemon worker pool once, lazily — a registry that
        never dispatches async never spawns a thread."""
        with self._ff_lock:
            if self._ff_workers_started:
                return
            self._ff_workers_started = True
            for i in range(self.max_async_concurrency):
                thread = threading.Thread(
                    target=self._ff_worker, daemon=True, name=f"EloraHookWorker-{i}"
                )
                thread.start()

    def _ff_worker(self) -> None:
        """One pool worker: take jobs until the process exits (daemon
        threads never block shutdown). A worker fault is logged, never
        fatal — the next job still runs."""
        while True:
            job = self._ff_queue.get()
            try:
                self._ff_run_job(*job)
            except Exception:  # noqa: BLE001 — belt and braces
                logger.exception("Async hook worker failed")
            finally:
                self._ff_queue.task_done()
                with self._ff_lock:
                    self._ff_inflight -= 1
                    self._ff_drained.notify_all()

    def _ff_run_job(
        self,
        hook: Hook,
        event: str,
        data: Dict[str, Any],
        ctx: Dict[str, Any],
        timeout_ms: int,
    ) -> None:
        """Run one hook on a worker thread with an informational
        watchdog. The watchdog only logs — it cannot stop the handler
        (no safe way to kill a Python thread), exactly as OpenClaw's
        docs state there is no cancellation signal."""
        timed_out = [False]

        def _on_timeout() -> None:
            timed_out[0] = True
            with self._ff_lock:
                self.stats["asyncTimeouts"] += 1
            logger.warning("hook %s: timed out after %sms", hook.name, timeout_ms)

        timer = threading.Timer(timeout_ms / 1000.0, _on_timeout)
        timer.daemon = True
        timer.start()
        try:
            if hook.arity == 3:
                hook.handler(event, dict(data), dict(ctx))
            else:
                hook.handler(event, dict(data))
        except Exception:
            with self._ff_lock:
                self.stats["asyncHandlerErrors"] += 1
            if not timed_out[0]:
                # OpenClaw's rule: a timeout already logged must not
                # double-report the eventual failure.
                logger.exception("Hook %s failed on event %s", hook.name, event)
        finally:
            timer.cancel()
