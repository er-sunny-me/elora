"""Agent skills for Rose — the OpenClaw / OpenHands SKILL.md system, in
Rose's own Python architecture (Run 70, NEW MANDATE #1).

**Source + credit.** The format comes from the AgentSkills spec as both
projects use it: OpenClaw's skill system (``docs/tools/skills.md`` in the
local clone ``~/workspace/agent-refs/openclaw`` — SKILL.md with YAML
frontmatter, ``name`` + ``description`` required, ``metadata.openclaw``
gating, discovery of ``SKILL.md`` anywhere under a root, same-name
precedence, lexical search with names/descriptions weighted over body text,
256 KiB read cap, companion reads guarded under the skill directory) and
OpenHands' project skills (``.agents/skills/*/SKILL.md`` in the local clone
``~/workspace/agent-refs/openhands`` — same frontmatter shape, "invoke every
applicable skill before changing that area"). Both projects are MIT-licensed;
this is a from-scratch Python implementation of the documented format, not a
copy of either codebase (OpenClaw's loader is TypeScript, OpenHands' skills
are just the markdown files) — the adaptation decisions are Rose's own and
are marked below.

**What a skill is here.** A folder with a ``SKILL.md``: YAML frontmatter
(``name``, ``description``, optional ``user-invocable`` /
``disable-model-invocation`` / ``metadata.openclaw`` gating) plus a markdown
body that teaches the agent the workflow for one kind of goal. The body may
reference companion files (``references/...``) and may use ``{baseDir}`` for
the skill folder path, as in OpenClaw.

**How Rose uses it.** The planner consults the registry when a goal comes
in (see ``goal_decomposer.py`` / ``planner.py``): the best-matching skill is
recorded on the plan report, and on the LLM-decomposition path its body is
included in the decomposition prompt, so the model follows the skill's
workflow — the same moment OpenClaw loads a skill into the agent's context.
Template decompositions are fixed step sequences, so a matched skill there is
recorded but does not rewrite the template (documented, not hidden).

**Rose's own adaptations (where this differs from OpenClaw on purpose):**

* Matching is deterministic and offline — keyword overlap over the skill's
  name (x3) and description (x1), exact skill-name mention ranks first.
  OpenClaw lets the model decide; Rose has no model in this path, so the
  score is a measured number with a calibrated threshold, never a guess.
* Frontmatter is parsed by a small YAML-subset parser (mappings by
  indentation, block sequences of scalars or mappings, flow lists/maps,
  quoted strings, booleans, ``>``/``|`` block scalars). Rose has no PyYAML
  dependency, so this parser IS the fallback OpenClaw documents ("YAML
  first; if that fails, a single-line-only parser") — a file it cannot
  parse is invalid, reported, and skipped. A nested block sequence
  (``- - x``) is the one shape it refuses, deliberately.
* Gating is the documented subset: ``metadata.openclaw.os`` (win32/linux/
  darwin, ``macos`` = darwin), ``requires.bins`` (on PATH),
  ``requires.env`` (present in the environment); ``always: true`` bypasses
  the requires checks, never the OS filter — the OpenClaw rule. A skill that
  fails gating stays in the inventory (visible, listed) but is never
  matched: OpenClaw's inventory / readiness / visibility split.
* Discovery depth is 6 levels under a root, hidden directories and
  ``node_modules`` are skipped, and an invalid file never stops its
  siblings loading — the OpenClaw rules, verbatim in behaviour.
"""
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

#: Discovery never walks deeper than this below a skill root (OpenClaw rule).
_MAX_DISCOVERY_DEPTH = 6
#: A skill body / companion read larger than this is rejected, not
#: truncated (OpenClaw's 256 KiB skills_read rule).
_MAX_SKILL_BYTES = 256 * 1024
#: Descriptions are capped at this length in listings (OpenClaw's search
#: result cap, 512 UTF-16 code units — chars are close enough here).
_MAX_DESCRIPTION_LEN = 512
#: A skill name is a lowercase slug, at most this long.
_MAX_NAME_LEN = 64
_NAME_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
#: Words that carry no meaning for matching (goal text is full of them).
_STOPWORDS = frozenset(
    """
    a an the and or of to in on for with me my please can could would should
    will just do does did is are was were be been it its this that these those
    what how when where who whom why there here then than so such as at by from
    into over under about after before between through during without within
    i you he she we they them his her their our your us him
    """.split()
)
_TOKEN_RE = re.compile(r"[a-z0-9]+")

#: The score at/above which a skill counts as matching a goal. Calibrated
#: by probe (see tests/test_skills.py::TestMatcherCalibration): true matches
#: on the bundled skills score >= 0.17, unrelated goals score 0, so the bar
#: sits in the measured gap. A single shared trigger word can still match
#: ("compare notes with my friend" scores like a real compare) — a keyword
#: matcher cannot tell a comparison from a verb with another object, and
#: the planner's own template reads that goal the same way; it is a
#: documented limitation, not a hidden one.
_MATCH_THRESHOLD = 0.15


def _tokens(text: str) -> List[str]:
    """Lowercase word tokens of ``text`` with stopwords removed."""
    return [t for t in _TOKEN_RE.findall((text or "").lower()) if t not in _STOPWORDS]


def _name_tokens(name: str) -> List[str]:
    """A skill name's tokens: the hyphen parts, e.g. ``research-topic`` ->
    ``["research", "topic"]``."""
    return [t for t in (name or "").lower().split("-") if t]


# ---------------------------------------------------------------------------
# Frontmatter: a small YAML-subset parser (see module docstring).
# ---------------------------------------------------------------------------


def _strip_comment(value: str) -> str:
    """Remove a trailing ``# comment`` from an unquoted scalar value."""
    in_single = in_double = False
    for i, ch in enumerate(value):
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif ch == "#" and not in_single and not in_double:
            before = value[:i]
            if before == "" or before[-1] in " \t":
                return before.rstrip()
    return value


def _parse_scalar(raw: str) -> Any:
    """One scalar value: quoted string, bool, flow list/map, or plain text."""
    text = raw.strip()
    if text == "":
        return ""
    if len(text) >= 2 and text[0] == text[-1] and text[0] in "\"'":
        return text[1:-1]
    low = text.lower()
    if low in ("true", "yes", "on"):
        return True
    if low in ("false", "no", "off"):
        return False
    if text.startswith("[") and text.endswith("]"):
        inner = text[1:-1].strip()
        if not inner:
            return []
        return [_parse_scalar(part) for part in _split_flow(inner)]
    if text.startswith("{") and text.endswith("}"):
        try:
            parsed = json.loads(text)
        except (ValueError, TypeError):
            raise ValueError(f"not a JSON object: {text[:60]!r}")
        if not isinstance(parsed, dict):
            raise ValueError(f"not a JSON object: {text[:60]!r}")
        return parsed
    return _strip_comment(text)


def _split_flow(inner: str) -> List[str]:
    """Split a flow-list body on top-level commas (quotes respected)."""
    parts: List[str] = []
    depth = 0
    in_single = in_double = False
    buf: List[str] = []
    for ch in inner:
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif not in_single and not in_double:
            if ch in "[{":
                depth += 1
            elif ch in "]}":
                depth -= 1
            elif ch == "," and depth == 0:
                parts.append("".join(buf))
                buf = []
                continue
        buf.append(ch)
    parts.append("".join(buf))
    return parts


def _parse_sequence(lines: List[str], start: int, indent: int) -> Tuple[List[Any], int]:
    """Parse a YAML block sequence starting at ``lines[start]``.

    Items sit at ``indent`` and start with ``- `` (or a bare ``-``). An item
    is a scalar (``- git``), a mapping (``- kind: go`` plus continuation
    keys at the key column — parsed by ``_parse_block`` on a rewritten
    first line), or a nested block under a bare dash. A ``- - x`` nested
    sequence item is not supported and raises ValueError — frontmatter
    never needs it, and guessing would hide a typo.
    """
    items: List[Any] = []
    i = start
    while i < len(lines):
        line = lines[i]
        if not line.strip() or line.lstrip().startswith("#"):
            i += 1
            continue
        line_indent = len(line) - len(line.lstrip(" "))
        if line_indent != indent:
            break
        stripped = line.strip()
        if stripped != "-" and not stripped.startswith("- "):
            break
        rest = stripped[1:].strip()
        if rest == "":
            # Bare dash: a nested block on the following lines, or an
            # empty item when nothing deeper follows.
            j = i + 1
            while j < len(lines) and (not lines[j].strip() or lines[j].lstrip().startswith("#")):
                j += 1
            if j < len(lines):
                nxt_indent = len(lines[j]) - len(lines[j].lstrip(" "))
                nxt = lines[j].strip()
                if nxt_indent > indent and re.match(r"^[A-Za-z0-9_.-]+\s*:", nxt):
                    nested, j = _parse_block(lines, j, nxt_indent)
                    items.append(nested)
                    i = j
                    continue
                if nxt_indent > indent and (nxt == "-" or nxt.startswith("- ")):
                    nested, j = _parse_sequence(lines, j, nxt_indent)
                    items.append(nested)
                    i = j
                    continue
            items.append("")
            i += 1
            continue
        if rest.startswith("- ") or rest == "-":
            raise ValueError(f"nested sequence item not supported at line {i + 1}: {stripped[:60]!r}")
        # Mapping item: `- key: value` — the colon must be followed by a
        # space or end of line, so `- http://x` stays a plain scalar.
        if re.match(r"^[A-Za-z0-9_.-]+:(?:\s+.*|\s*)$", rest):
            key_indent = indent + 2
            rewritten = list(lines)
            rewritten[i] = " " * key_indent + rest
            nested, j = _parse_block(rewritten, i, key_indent)
            items.append(nested)
            i = j
            continue
        items.append(_parse_scalar(rest))
        i += 1
    return items, i


def _parse_block(lines: List[str], start: int, indent: int) -> Tuple[Dict[str, Any], int]:
    """Parse an indented mapping starting at ``lines[start]``.

    Returns ``(mapping, next_index)``. A key with an empty value followed by
    more-indented lines becomes a nested mapping, or a block sequence when
    those lines start with ``-`` (a sequence may also sit at the same indent
    as its key, which YAML allows); a ``>``/``|`` value consumes the
    indented lines as a block scalar. Anything else on a line at this level
    raises ValueError — the file is invalid, not half-parsed.
    """
    out: Dict[str, Any] = {}
    i = start
    while i < len(lines):
        line = lines[i]
        if not line.strip() or line.lstrip().startswith("#"):
            i += 1
            continue
        line_indent = len(line) - len(line.lstrip(" "))
        if line_indent < indent:
            break
        if line_indent > indent:
            raise ValueError(f"unexpected indent at line {i + 1}: {line.strip()[:60]!r}")
        stripped = line.strip()
        m = re.match(r"^([A-Za-z0-9_.-]+)\s*:\s*(.*)$", stripped)
        if not m:
            raise ValueError(f"not a key: value line {i + 1}: {stripped[:60]!r}")
        key, raw = m.group(1), m.group(2)
        if key in out:
            raise ValueError(f"duplicate key {key!r} at line {i + 1}")
        # Block scalar: `key: >` / `key: |` consumes the indented lines.
        if raw in (">", "|", ">-", "|-", ">+", "|+"):
            folded = raw.startswith(">")
            collected: List[str] = []
            i += 1
            while i < len(lines):
                nxt = lines[i]
                if not nxt.strip():
                    collected.append("")
                    i += 1
                    continue
                nxt_indent = len(nxt) - len(nxt.lstrip(" "))
                if nxt_indent <= indent:
                    break
                collected.append(nxt.strip())
                i += 1
            while collected and collected[-1] == "":
                collected.pop()
            out[key] = " ".join(collected) if folded else "\n".join(collected)
            continue
        if raw == "":
            # Nested mapping, block sequence, or an empty value when nothing
            # follows.
            j = i + 1
            while j < len(lines) and (not lines[j].strip() or lines[j].lstrip().startswith("#")):
                j += 1
            if j < len(lines):
                nxt_indent = len(lines[j]) - len(lines[j].lstrip(" "))
                nxt = lines[j].strip()
                if nxt_indent >= indent and (nxt == "-" or nxt.startswith("- ")):
                    seq, j = _parse_sequence(lines, j, nxt_indent)
                    out[key] = seq
                    i = j
                    continue
                if nxt_indent > indent:
                    nested, j = _parse_block(lines, j, nxt_indent)
                    out[key] = nested
                    i = j
                    continue
            out[key] = ""
            i += 1
            continue
        out[key] = _parse_scalar(raw)
        i += 1
    return out, i


def parse_frontmatter(content: str) -> Tuple[Dict[str, Any], str]:
    """Split ``SKILL.md`` content into ``(frontmatter, body)``.

    The file must start with a ``---`` line and close with a second one;
    the body is everything after the closing fence. Raises ValueError on a
    missing fence or an unparsable block — the caller reports the skill as
    invalid and skips it.
    """
    lines = content.splitlines()
    if not lines or lines[0].strip() != "---":
        raise ValueError("SKILL.md must start with a '---' frontmatter fence")
    try:
        close = next(i for i in range(1, len(lines)) if lines[i].strip() == "---")
    except StopIteration:
        raise ValueError("SKILL.md frontmatter fence never closes")
    frontmatter, _ = _parse_block(lines[1:close], 0, 0)
    body = "\n".join(lines[close + 1 :]).lstrip("\n")
    return frontmatter, body


# ---------------------------------------------------------------------------
# Skill record + gating
# ---------------------------------------------------------------------------


def _as_bool(value: Any, default: bool = True) -> bool:
    """A frontmatter flag as a bool: real bools as-is, anything else truthy."""
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        low = value.strip().lower()
        if low in ("true", "yes", "on"):
            return True
        if low in ("false", "no", "off"):
            return False
    return bool(value)


def _as_str_list(value: Any) -> List[str]:
    """A frontmatter value as a list of strings (flow list, or one value)."""
    if isinstance(value, list):
        return [str(v).strip() for v in value if str(v).strip()]
    if isinstance(value, str) and value.strip():
        return [value.strip()]
    return []


def _parse_allowed_tools(value: Any) -> List[str]:
    """Agent Skills ``allowed-tools``: YAML list, or space/comma string.

    Tool names keep their original case (Rose tool names are snake_case,
    MCP tools are ``mcp__server__tool``); duplicates collapse, order kept.
    """
    raw: List[str] = []
    if isinstance(value, list):
        raw = [str(v) for v in value]
    elif isinstance(value, str):
        raw = re.split(r"[\s,]+", value)
    out: List[str] = []
    for item in raw:
        name = item.strip().strip("'\"")
        if name and name not in out:
            out.append(name)
    return out


#: Companion resource folders in the Agent Skills standard.
_RESOURCE_DIRS = ("scripts", "references", "assets")
_MAX_RESOURCE_FILES = 100
#: Install safety caps (a skill is instructions + small helpers, not a repo).
_MAX_INSTALL_BYTES = 10 * 1024 * 1024
_MAX_INSTALL_FILES = 200
_SECRET_BASENAMES = frozenset({
    ".env", "credentials", "credentials.json", "service-account.json",
    "id_rsa", "id_ed25519", "id_ecdsa", "id_dsa", ".netrc", ".credentials",
})
_SECRET_SUFFIXES = (".pem", ".key", ".pfx", ".p12", ".kdbx")
_SCRIPT_INTERPRETERS = {
    ".py": lambda: [sys.executable],
    ".js": lambda: ["node"],
    ".sh": lambda: ["bash"],
    ".ps1": lambda: ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File"],
}


@dataclass
class Skill:
    """One discovered skill: its parsed frontmatter plus its body.

    ``source`` names the root it came from (``"bundled"`` for the shipped
    ``skills/`` directory, the root path otherwise). ``eligible`` is the
    gating verdict — an ineligible skill stays in the inventory but is
    never matched (OpenClaw's readiness split).
    """

    name: str
    description: str
    path: str
    skill_dir: str
    body: str
    source: str
    user_invocable: bool = True
    disable_model_invocation: bool = False
    metadata: Dict[str, Any] = field(default_factory=dict)
    eligible: bool = True
    ineligible_reason: str = ""
    #: Agent Skills standard fields (Skills v2). Empty allowed_tools means
    #: unrestricted (backward compatible with every pre-v2 skill).
    allowed_tools: List[str] = field(default_factory=list)
    license: str = ""
    compatibility: str = ""
    version: str = ""

    def resources(self) -> Dict[str, List[str]]:
        """Companion files under scripts/ references/ assets/ (relative
        POSIX paths, capped). Progressive disclosure stage 3 inventory."""
        out: Dict[str, List[str]] = {}
        base = Path(self.skill_dir)
        for kind in _RESOURCE_DIRS:
            folder = base / kind
            files: List[str] = []
            if folder.is_dir():
                for dirpath, dirnames, filenames in os.walk(folder):
                    dirnames[:] = [d for d in dirnames if not d.startswith(".")]
                    for fn in sorted(filenames):
                        rel = Path(dirpath, fn).relative_to(base).as_posix()
                        files.append(rel)
                        if len(files) >= _MAX_RESOURCE_FILES:
                            break
                    if len(files) >= _MAX_RESOURCE_FILES:
                        break
            out[kind] = files
        return out

    def summary(self) -> Dict[str, Any]:
        """The listing shape: name + description (capped, OpenClaw's 512)
        + where it came from + whether it can run here."""
        return {
            "name": self.name,
            "description": self.description[:_MAX_DESCRIPTION_LEN],
            "source": self.source,
            "eligible": self.eligible,
            "ineligibleReason": self.ineligible_reason or None,
            "userInvocable": self.user_invocable,
            "allowedTools": list(self.allowed_tools),
            "license": self.license or None,
            "compatibility": self.compatibility or None,
            "version": self.version or None,
            "resources": self.resources(),
        }

    def match_summary(self, score: float) -> Dict[str, Any]:
        """The shape a plan report carries for a matched skill."""
        out = self.summary()
        out["score"] = round(score, 3)
        return out

    def read_body(self) -> str:
        """The full instruction body, with ``{baseDir}`` resolved to the
        skill folder (OpenClaw's placeholder rule)."""
        return self.body.replace("{baseDir}", self.skill_dir)


def _openclaw_block(metadata: Any) -> Dict[str, Any]:
    """The ``metadata.openclaw`` gating block, or {} when absent/malformed.

    Accepts the two documented shapes: a mapping, or the inline JSON form
    (``metadata: {"openclaw": {...}}``) which the frontmatter parser already
    turned into a dict.
    """
    if not isinstance(metadata, dict):
        return {}
    block = metadata.get("openclaw")
    return block if isinstance(block, dict) else {}


def _check_eligibility(meta: Dict[str, Any]) -> Tuple[bool, str]:
    """Gating verdict for a skill: (eligible, reason).

    ``os`` is a hard platform filter (``always`` does not override it);
    ``requires.bins`` must all be on PATH and ``requires.env`` must all be
    set, unless ``always: true`` bypasses the requires checks. The check
    reads the live platform / PATH / environment at discovery time.
    """
    block = _openclaw_block(meta.get("metadata"))
    if not block:
        return True, ""
    import platform

    os_list = [o.lower() for o in _as_str_list(block.get("os"))]
    if os_list:
        system = platform.system().lower()
        current = {"windows": "win32", "darwin": "darwin", "linux": "linux"}.get(system, system)
        wanted = {"darwin" if o == "macos" else o for o in os_list}
        if current not in wanted:
            return False, f"os {current!r} not in {sorted(wanted)}"
    if block.get("always") is True:
        return True, ""
    requires = block.get("requires")
    if isinstance(requires, dict):
        for binary in _as_str_list(requires.get("bins")):
            if shutil.which(binary) is None:
                return False, f"required binary {binary!r} not on PATH"
        for var in _as_str_list(requires.get("env")):
            if not os.environ.get(var):
                return False, f"required env var {var!r} not set"
    return True, ""


# ---------------------------------------------------------------------------
# Registry
# ---------------------------------------------------------------------------


def _bundled_skill_dirs() -> List[str]:
    """The bundled skills directory (``<repo>/skills``), when it exists."""
    root = Path(__file__).resolve().parents[2]
    bundled = root / "skills"
    return [str(bundled)] if bundled.is_dir() else []


def _default_skill_dirs() -> List[str]:
    """Ordered skill roots: workspace ``skills/`` first, bundled ``<repo>/skills`` second."""
    dirs: List[str] = []
    try:
        from src.core.workspace_manager import get_workspace_paths

        ws_skills = get_workspace_paths().get("skills_dir", "")
        if ws_skills and os.path.isdir(ws_skills):
            dirs.append(ws_skills)
    except Exception:
        pass
    for b in _bundled_skill_dirs():
        if b not in dirs:
            dirs.append(b)
    return dirs


class SkillUsageStore:
    """Per-skill activation/outcome counters, persisted as one JSON file.

    Best-effort by design: a broken/unwritable stats file never blocks a
    skill from running — counters just stay in memory for the session.
    """

    def __init__(self, path: Optional[str] = None):
        self.path = path
        self._lock = threading.Lock()
        self._data: Dict[str, Dict[str, Any]] = {}
        if path:
            try:
                raw = json.loads(Path(path).read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    self._data = {str(k): dict(v) for k, v in raw.items() if isinstance(v, dict)}
            except Exception:
                self._data = {}

    def _save(self) -> None:
        if not self.path:
            return
        try:
            target = Path(self.path)
            target.parent.mkdir(parents=True, exist_ok=True)
            tmp = target.with_suffix(".tmp")
            tmp.write_text(json.dumps(self._data, indent=1, sort_keys=True), encoding="utf-8")
            os.replace(tmp, target)
        except Exception:
            pass

    def record_activation(self, name: str) -> Dict[str, Any]:
        with self._lock:
            entry = self._data.setdefault(name, {"activations": 0, "successes": 0, "failures": 0})
            entry["activations"] = int(entry.get("activations", 0)) + 1
            entry["lastUsedAt"] = int(time.time())
            self._save()
            return dict(entry)

    def record_outcome(self, name: str, success: bool) -> Dict[str, Any]:
        with self._lock:
            entry = self._data.setdefault(name, {"activations": 0, "successes": 0, "failures": 0})
            key = "successes" if success else "failures"
            entry[key] = int(entry.get(key, 0)) + 1
            entry["lastUsedAt"] = int(time.time())
            self._save()
            return dict(entry)

    def usage(self, name: str) -> Dict[str, Any]:
        with self._lock:
            entry = dict(self._data.get(name) or {})
        activations = int(entry.get("activations", 0))
        successes = int(entry.get("successes", 0))
        failures = int(entry.get("failures", 0))
        decided = successes + failures
        return {
            "activations": activations,
            "successes": successes,
            "failures": failures,
            "successRate": round(successes / decided, 3) if decided else None,
            "lastUsedAt": entry.get("lastUsedAt"),
        }


def _default_usage_path() -> Optional[str]:
    try:
        from src.core.workspace_manager import get_workspace_paths

        return os.path.join(get_workspace_paths()["db_dir"], "skill_usage.json")
    except Exception:
        return None


class SkillRegistry:
    """Discovers SKILL.md files under ordered roots and matches goals.

    Roots are precedence-ordered, first = highest (OpenClaw's table:
    workspace ``skills/`` first, bundled last). A name claimed in two
    roots keeps the first root's copy; the collision is recorded, not
    hidden. Discovery is explicit — call :meth:`discover` (or
    :meth:`refresh`) before matching; the constructor only remembers the
    roots so a registry built for tests never touches the disk by
    accident.
    """

    def __init__(self, dirs: Optional[List[str]] = None, stats_path: Optional[str] = None):
        self._use_default_dirs: bool = dirs is None
        self.dirs: List[str] = list(dirs) if dirs is not None else _default_skill_dirs()
        # Explicit dirs (tests, custom roots) stay disk-light: no stats
        # file unless the caller names one. Default registry persists
        # usage counters in the workspace DB folder.
        if stats_path is None and dirs is None:
            stats_path = _default_usage_path()
        self.usage_store = SkillUsageStore(stats_path)
        self.skills: Dict[str, Skill] = {}
        #: name -> reason, for files that failed to parse or validate.
        self.errors: Dict[str, str] = {}
        #: (name, winning source, losing source) for same-name collisions.
        self.collisions: List[Tuple[str, str, str]] = []
        #: roots that did not exist at discovery time (not an error).
        self.missing_dirs: List[str] = []
        self._discovered = False

    # ---- discovery ----

    def discover(self) -> "SkillRegistry":
        """(Re)scan every root. Returns self, so callers can chain."""
        if self._use_default_dirs:
            self.dirs = _default_skill_dirs()
        self.skills = {}
        self.errors = {}
        self.collisions = []
        self.missing_dirs = []
        bundled = {str(Path(b).resolve()) for b in _bundled_skill_dirs()}
        for root in self.dirs:
            root_path = Path(root)
            if not root_path.is_dir():
                self.missing_dirs.append(root)
                continue
            source = "bundled" if str(root_path.resolve()) in bundled else root
            for dirpath, dirnames, filenames in os.walk(root_path):
                rel = Path(dirpath).relative_to(root_path)
                depth = 0 if str(rel) == "." else len(rel.parts)
                if depth > _MAX_DISCOVERY_DEPTH:
                    dirnames[:] = []
                    continue
                dirnames[:] = [d for d in dirnames if not d.startswith(".") and d != "node_modules"]
                if "SKILL.md" not in filenames:
                    continue
                # Finding SKILL.md ends traversal below this directory
                # (OpenClaw's grouped-discovery rule).
                dirnames[:] = []
                self._load_one(Path(dirpath) / "SKILL.md", source)
        self._discovered = True
        return self

    def refresh(self) -> "SkillRegistry":
        """Re-discover (the snapshot refresh: a changed file replaces its
        facts; an unchanged one keeps them)."""
        return self.discover()

    def _load_one(self, path: Path, source: str) -> None:
        """Parse one SKILL.md into the registry, or record why it failed."""
        label = path.parent.name
        try:
            raw = path.read_bytes()
        except OSError as e:
            self.errors[label] = f"unreadable: {e}"
            return
        if len(raw) > _MAX_SKILL_BYTES:
            self.errors[label] = f"SKILL.md is {len(raw)} bytes (max {_MAX_SKILL_BYTES})"
            return
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            self.errors[label] = "SKILL.md is not valid UTF-8"
            return
        try:
            frontmatter, body = parse_frontmatter(text)
        except ValueError as e:
            self.errors[label] = f"invalid frontmatter: {e}"
            return
        name = frontmatter.get("name")
        if name is None or (isinstance(name, str) and not name.strip()):
            # OpenClaw: the name falls back to the directory name.
            name = path.parent.name
        if not isinstance(name, str) or not _NAME_RE.match(name) or len(name) > _MAX_NAME_LEN:
            self.errors[label] = f"invalid skill name {name!r}"
            return
        description = frontmatter.get("description")
        if not isinstance(description, str) or not description.strip():
            self.errors[label] = "missing or empty 'description' in frontmatter"
            return
        metadata = frontmatter.get("metadata")
        if metadata is not None and not isinstance(metadata, dict):
            self.errors[label] = "'metadata' must be a mapping"
            return
        eligible, reason = _check_eligibility({"metadata": metadata or {}})
        meta = metadata if isinstance(metadata, dict) else {}
        version = frontmatter.get("version", meta.get("version", ""))
        skill = Skill(
            name=name,
            description=description.strip(),
            path=str(path),
            skill_dir=str(path.parent),
            body=body,
            source=source,
            user_invocable=_as_bool(frontmatter.get("user-invocable", True)),
            disable_model_invocation=_as_bool(frontmatter.get("disable-model-invocation", False), False),
            metadata=meta,
            eligible=eligible,
            ineligible_reason=reason,
            allowed_tools=_parse_allowed_tools(frontmatter.get("allowed-tools")),
            license=str(frontmatter.get("license") or "").strip(),
            compatibility=str(frontmatter.get("compatibility") or "").strip(),
            version=str(version or "").strip(),
        )
        if name in self.skills:
            self.collisions.append((name, self.skills[name].source, source))
            return
        self.skills[name] = skill

    # ---- listing / reading ----

    def list(self, include_ineligible: bool = True) -> List[Dict[str, Any]]:
        """All skills as summaries, name-sorted. Ineligible ones are listed
        (inventory) unless the caller asks only for usable ones."""
        if not self._discovered:
            self.discover()
        out = []
        for s in sorted(self.skills.values(), key=lambda s: s.name):
            if include_ineligible or s.eligible:
                item = s.summary()
                item["usage"] = self.usage_store.usage(s.name)
                out.append(item)
        return out

    def record_activation(self, name: str) -> Dict[str, Any]:
        return self.usage_store.record_activation(name)

    def record_outcome(self, name: str, success: bool) -> Dict[str, Any]:
        return self.usage_store.record_outcome(name, success)

    def get(self, name: str) -> Optional[Skill]:
        """One skill by exact name, or None."""
        if not self._discovered:
            self.discover()
        return self.skills.get(name)

    def read(self, name: str) -> str:
        """A skill's full instruction body (``{baseDir}`` resolved).

        Raises KeyError for an unknown name — the caller names the skill,
        so a silent empty body would be worse than the error.
        """
        skill = self.get(name)
        if skill is None:
            raise KeyError(f"unknown skill {name!r}")
        return skill.read_body()

    def read_reference(self, name: str, relative_path: str) -> str:
        """A companion file under the skill's directory (``references/...``).

        The path must stay inside the skill directory (traversal rejected),
        be a regular file, UTF-8, and at most 256 KiB — OpenClaw's
        companion-read rules.
        """
        skill = self.get(name)
        if skill is None:
            raise KeyError(f"unknown skill {name!r}")
        base = Path(skill.skill_dir).resolve()
        target = (base / relative_path).resolve()
        if base not in target.parents and target != base:
            raise ValueError(f"reference {relative_path!r} escapes the skill directory")
        if not target.is_file():
            raise FileNotFoundError(f"no such reference {relative_path!r} in skill {name!r}")
        raw = target.read_bytes()
        if len(raw) > _MAX_SKILL_BYTES:
            raise ValueError(f"reference {relative_path!r} is {len(raw)} bytes (max {_MAX_SKILL_BYTES})")
        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError:
            raise ValueError(f"reference {relative_path!r} is not valid UTF-8")

    # ---- matching ----

    def _score(self, goal: str, skill: Skill) -> float:
        """Lexical match score for one goal against one skill.

        Name tokens count x3, description tokens x1 (OpenClaw weights names
        and descriptions over body text; Rose scores name over description
        the same way). A goal that names the skill outright scores 1.0 —
        exact names rank first. The score is the weighted hit count over a
        short-goal budget (3 + goal tokens): a goal that shares the skill's
        words scores high, while one word shared with a long description
        does not — the denominator is the goal's, not the description's, so
        a long description cannot dilute a real match. Capped at 1.0.
        """
        goal_lower = (goal or "").lower()
        if skill.name.lower() in goal_lower:
            return 1.0
        goal_tokens = set(_tokens(goal))
        if not goal_tokens:
            return 0.0
        name_tokens = set(_name_tokens(skill.name))
        desc_tokens = set(_tokens(skill.description))
        hits = 3 * len(goal_tokens & name_tokens) + len(goal_tokens & desc_tokens)
        return min(1.0, hits / (3 + len(goal_tokens)))

    def match(self, goal: Any, limit: int = 3) -> List[Tuple[Skill, float]]:
        """Skills matching ``goal``, best first, above the threshold.

        Ineligible skills and ``disable-model-invocation`` skills never
        match automatically (OpenClaw keeps the latter out of the model's
        normal prompt); they stay listable and readable directly. A
        non-string or empty goal matches nothing — that is an empty result,
        not an exception.
        """
        if not self._discovered:
            self.discover()
        if not isinstance(goal, str) or not goal.strip():
            return []
        scored: List[Tuple[Skill, float]] = []
        for skill in self.skills.values():
            if not skill.eligible or skill.disable_model_invocation:
                continue
            score = self._score(goal, skill)
            if score >= _MATCH_THRESHOLD:
                # Usage is only a tie-breaker (max +0.02): a skill with a
                # proven record edges out an equal lexical match, but can
                # never outrank a clearly better textual match.
                usage = self.usage_store.usage(skill.name)
                decided = usage["successes"] + usage["failures"]
                bonus = 0.02 * usage["successRate"] if decided >= 3 and usage["successRate"] is not None else 0.0
                scored.append((skill, score + bonus))
        scored.sort(key=lambda item: (-item[1], item[0].name))
        return scored[: max(0, limit)]

    def best_match(self, goal: Any) -> Optional[Tuple[Skill, float]]:
        """The single best-matching skill for ``goal``, or None."""
        hits = self.match(goal, limit=1)
        return hits[0] if hits else None

    def get_stats(self) -> Dict[str, Any]:
        """Discovery stats: inventory size, gating, errors, collisions."""
        return {
            "skills": len(self.skills),
            "eligible": sum(1 for s in self.skills.values() if s.eligible),
            "ineligible": sum(1 for s in self.skills.values() if not s.eligible),
            "errors": len(self.errors),
            "collisions": len(self.collisions),
            "missingDirs": list(self.missing_dirs),
        }


def validate_skill_slug(raw_name: str) -> str:
    """Validate and return a safe lowercase skill slug (`my-skill-name`)."""
    slug = re.sub(r"[^a-z0-9-]+", "-", str(raw_name or "").strip().lower()).strip("-")
    if not slug or len(slug) > _MAX_NAME_LEN or not _NAME_RE.match(slug):
        raise ValueError(f"Invalid skill slug {raw_name!r}; expected lowercase letters/digits/hyphens.")
    return slug


def _render_yaml_scalar(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    return json.dumps(str(value or ""), ensure_ascii=False)


def save_skill_markdown(
    target_dir: str,
    slug: str,
    description: str,
    body: str,
    metadata: Optional[Dict[str, Any]] = None,
    *,
    overwrite: bool = True,
    allowed_tools: Optional[List[str]] = None,
    license: str = "",
    compatibility: str = "",
    version: str = "",
) -> Dict[str, Any]:
    """Validate, atomically write `<target_dir>/<slug>/SKILL.md`, and parse-check it."""
    clean_slug = validate_skill_slug(slug)
    desc = re.sub(r"\s+", " ", str(description or "")).strip()[:_MAX_DESCRIPTION_LEN]
    if not desc:
        raise ValueError("Skill 'description' must be non-empty.")
    clean_body = str(body or "").strip()
    if not clean_body:
        raise ValueError("Skill 'body' instructions must be non-empty.")

    fm_lines = [
        "---",
        f"name: {clean_slug}",
        f"description: {_render_yaml_scalar(desc)}",
    ]
    tools = _parse_allowed_tools(allowed_tools or [])
    if tools:
        fm_lines.append(f"allowed-tools: [{', '.join(_render_yaml_scalar(t) for t in tools)}]")
    if str(license or "").strip():
        fm_lines.append(f"license: {_render_yaml_scalar(str(license).strip())}")
    if str(compatibility or "").strip():
        fm_lines.append(f"compatibility: {_render_yaml_scalar(str(compatibility).strip())}")
    if str(version or "").strip():
        fm_lines.append(f"version: {_render_yaml_scalar(str(version).strip())}")
    if isinstance(metadata, dict) and metadata:
        fm_lines.append("metadata:")
        oc = metadata.get("openclaw") if isinstance(metadata.get("openclaw"), dict) else metadata
        fm_lines.append("  openclaw:")
        for k, v in oc.items():
            key_str = re.sub(r"[^a-zA-Z0-9_-]", "", str(k))
            if not key_str:
                continue
            if isinstance(v, list):
                fm_lines.append(f"    {key_str}: [{', '.join(_render_yaml_scalar(x) for x in v)}]")
            elif isinstance(v, dict):
                fm_lines.append(f"    {key_str}:")
                for sk, sv in v.items():
                    sk_clean = re.sub(r"[^a-zA-Z0-9_-]", "", str(sk))
                    if sk_clean and isinstance(sv, list):
                        fm_lines.append(f"      {sk_clean}: [{', '.join(_render_yaml_scalar(x) for x in sv)}]")
                    elif sk_clean:
                        fm_lines.append(f"      {sk_clean}: {_render_yaml_scalar(sv)}")
            else:
                fm_lines.append(f"    {key_str}: {_render_yaml_scalar(v)}")
    fm_lines.append("---")
    content = "\n".join(fm_lines) + "\n\n" + clean_body + "\n"
    raw_bytes = content.encode("utf-8")
    if len(raw_bytes) > _MAX_SKILL_BYTES:
        raise ValueError(f"Skill exceeds max size ({_MAX_SKILL_BYTES} bytes).")
    parse_frontmatter(content)

    base = Path(target_dir).resolve()
    skill_dir = (base / clean_slug).resolve()
    if base not in skill_dir.parents:
        raise ValueError("Skill path escapes skills directory.")
    skill_path = skill_dir / "SKILL.md"
    existed = skill_path.exists()
    if existed and not overwrite:
        raise FileExistsError(f"Skill '{clean_slug}' already exists.")
    skill_dir.mkdir(parents=True, exist_ok=True)
    tmp_path = skill_dir / "SKILL.md.tmp"
    tmp_path.write_text(content, encoding="utf-8", newline="\n")
    os.replace(tmp_path, skill_path)
    return {
        "ok": True,
        "slug": clean_slug,
        "created": not existed,
        "path": str(skill_path),
        "bytes": len(raw_bytes),
    }


def delete_skill_dir(target_dir: str, slug: str) -> Dict[str, Any]:
    """Delete a workspace skill folder confined strictly under `target_dir`."""
    clean_slug = validate_skill_slug(slug)
    base = Path(target_dir).resolve()
    skill_dir = (base / clean_slug).resolve()
    if base not in skill_dir.parents:
        raise ValueError("Skill path escapes skills directory.")
    if not skill_dir.is_dir():
        return {"ok": False, "error": f"Workspace skill '{clean_slug}' not found."}
    shutil.rmtree(skill_dir)
    return {"ok": True, "deleted": clean_slug}


# ---------------------------------------------------------------------------
# Skills v2: validation, install, script execution
# ---------------------------------------------------------------------------


def _is_secret_file(path: Path) -> bool:
    base = path.name.lower()
    return base in _SECRET_BASENAMES or base.startswith(".env") or base.endswith(_SECRET_SUFFIXES)


def validate_skill_dir(skill_dir: str) -> Dict[str, Any]:
    """Validate one skill folder against the Agent Skills standard.

    Returns ``{ok, name, errors, warnings, files, bytes}`` — every problem
    is named plainly so an install failure is explainable to the user.
    """
    errors: List[str] = []
    warnings: List[str] = []
    root = Path(skill_dir)
    if not root.is_dir():
        return {"ok": False, "name": None, "errors": [f"not a directory: {skill_dir}"], "warnings": [], "files": 0, "bytes": 0}
    skill_md = root / "SKILL.md"
    if not skill_md.is_file():
        return {"ok": False, "name": None, "errors": ["SKILL.md missing"], "warnings": [], "files": 0, "bytes": 0}

    total_bytes = 0
    file_count = 0
    for dirpath, dirnames, filenames in os.walk(root):
        for d in list(dirnames):
            if (Path(dirpath) / d).is_symlink():
                errors.append(f"symlinked directory not allowed: {Path(dirpath, d).relative_to(root).as_posix()}")
                dirnames.remove(d)
        for fn in filenames:
            p = Path(dirpath) / fn
            file_count += 1
            if p.is_symlink():
                errors.append(f"symlink not allowed: {p.relative_to(root).as_posix()}")
                continue
            if _is_secret_file(p):
                errors.append(f"secret-like file must not ship in a skill: {p.relative_to(root).as_posix()}")
            try:
                total_bytes += p.stat().st_size
            except OSError:
                errors.append(f"unreadable file: {p.relative_to(root).as_posix()}")
    if file_count > _MAX_INSTALL_FILES:
        errors.append(f"too many files: {file_count} (max {_MAX_INSTALL_FILES})")
    if total_bytes > _MAX_INSTALL_BYTES:
        errors.append(f"skill too large: {total_bytes} bytes (max {_MAX_INSTALL_BYTES})")

    name = None
    try:
        raw = skill_md.read_bytes()
        if len(raw) > _MAX_SKILL_BYTES:
            errors.append(f"SKILL.md is {len(raw)} bytes (max {_MAX_SKILL_BYTES})")
        frontmatter, body = parse_frontmatter(raw.decode("utf-8"))
    except Exception as e:
        errors.append(f"invalid SKILL.md: {e}")
        return {"ok": False, "name": None, "errors": errors, "warnings": warnings,
                "files": file_count, "bytes": total_bytes}
    name = frontmatter.get("name")
    if not isinstance(name, str) or not _NAME_RE.match(name or "") or len(name or "") > _MAX_NAME_LEN:
        errors.append(f"invalid or missing skill name {name!r} (lowercase slug, max {_MAX_NAME_LEN} chars)")
        name = None
    elif name != root.name:
        errors.append(f"skill name {name!r} must match its folder name {root.name!r}")
    description = frontmatter.get("description")
    if not isinstance(description, str) or not description.strip():
        errors.append("missing or empty 'description' (it is the activation trigger)")
    elif len(description) > 1024:
        errors.append(f"description is {len(description)} chars (max 1024)")
    if not body.strip():
        errors.append("SKILL.md body is empty")
    elif len(body.splitlines()) > 500:
        warnings.append("body over 500 lines; move detail into references/")
    tools = frontmatter.get("allowed-tools")
    if tools is not None and not isinstance(tools, (str, list)):
        errors.append("'allowed-tools' must be a list or space-separated string")
    return {"ok": not errors, "name": name, "errors": errors, "warnings": warnings,
            "files": file_count, "bytes": total_bytes}


def _find_skill_root(base: Path) -> Optional[Path]:
    """Locate the folder containing SKILL.md inside an extracted tree."""
    if (base / "SKILL.md").is_file():
        return base
    candidates = []
    for dirpath, dirnames, filenames in os.walk(base):
        dirnames[:] = [d for d in dirnames if not d.startswith(".") and d != "node_modules"]
        if "SKILL.md" in filenames:
            candidates.append(Path(dirpath))
    if len(candidates) == 1:
        return candidates[0]
    return None


def _safe_extract_zip(zip_path: Path, dest: Path) -> None:
    with zipfile.ZipFile(zip_path) as zf:
        infos = zf.infolist()
        if len(infos) > _MAX_INSTALL_FILES * 4:
            raise ValueError(f"archive has too many entries ({len(infos)})")
        total = sum(i.file_size for i in infos)
        if total > _MAX_INSTALL_BYTES * 2:
            raise ValueError(f"archive too large when extracted ({total} bytes)")
        dest_resolved = dest.resolve()
        for info in infos:
            # Reject symlinks (unix mode symlink bit) and traversal.
            if (info.external_attr >> 16) & 0o170000 == 0o120000:
                raise ValueError(f"archive contains a symlink: {info.filename}")
            target = (dest / info.filename).resolve()
            if dest_resolved not in target.parents and target != dest_resolved:
                raise ValueError(f"archive entry escapes destination: {info.filename}")
        zf.extractall(dest)


_GITHUB_URL_RE = re.compile(
    r"^https://github\.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+?)(?:\.git)?"
    r"(?:/tree/([^/]+)(?:/(.*))?)?/?$"
)


def _download_github_skill(url: str, dest: Path, fetcher: Optional[Callable[[str], bytes]] = None) -> Path:
    m = _GITHUB_URL_RE.match(url.strip())
    if not m:
        raise ValueError("expected a https://github.com/<owner>/<repo>[/tree/<branch>/<path>] URL")
    owner, repo, branch, subpath = m.group(1), m.group(2), m.group(3), (m.group(4) or "").strip("/")
    branches = [branch] if branch else ["main", "master"]
    last_error: Optional[Exception] = None
    for br in branches:
        zip_url = f"https://codeload.github.com/{owner}/{repo}/zip/refs/heads/{br}"
        try:
            if fetcher is not None:
                data = fetcher(zip_url)
            else:
                req = urllib.request.Request(zip_url, headers={"User-Agent": "Rose-PC skill installer"})
                with urllib.request.urlopen(req, timeout=30) as resp:
                    data = resp.read(_MAX_INSTALL_BYTES * 2 + 1)
            if len(data) > _MAX_INSTALL_BYTES * 2:
                raise ValueError("downloaded archive too large")
            zip_path = dest / "skill.zip"
            zip_path.write_bytes(data)
            extract_dir = dest / "extracted"
            extract_dir.mkdir()
            _safe_extract_zip(zip_path, extract_dir)
            roots = [p for p in extract_dir.iterdir() if p.is_dir()]
            repo_root = roots[0] if len(roots) == 1 else extract_dir
            return (repo_root / subpath) if subpath else repo_root
        except Exception as e:  # try next default branch
            last_error = e
    raise ValueError(f"could not download skill from GitHub: {last_error}")


def install_skill(
    source: str,
    target_dir: str,
    *,
    overwrite: bool = False,
    fetcher: Optional[Callable[[str], bytes]] = None,
) -> Dict[str, Any]:
    """Install a skill from a local folder, local .zip, or GitHub URL.

    The skill is validated (name/folder match, description, size caps,
    no symlinks, no secret-like files) before anything lands in
    ``target_dir/<name>``. ``fetcher`` is injectable for tests.
    """
    src = str(source or "").strip()
    if not src:
        return {"ok": False, "error": "install source is required (folder, .zip, or GitHub URL)."}
    with tempfile.TemporaryDirectory(prefix="rose-skill-") as tmp:
        tmp_path = Path(tmp)
        try:
            if src.startswith("https://github.com/"):
                candidate = _download_github_skill(src, tmp_path, fetcher=fetcher)
            elif src.lower().endswith(".zip") and Path(src).is_file():
                extract_dir = tmp_path / "extracted"
                extract_dir.mkdir()
                _safe_extract_zip(Path(src), extract_dir)
                candidate = extract_dir
            elif Path(src).is_dir():
                candidate = Path(src)
            else:
                return {"ok": False, "error": f"source not found or unsupported: {src!r} "
                        "(expected a local folder, a .zip file, or a https://github.com/... URL)"}
        except ValueError as e:
            return {"ok": False, "error": str(e)}
        root = _find_skill_root(candidate)
        if root is None:
            return {"ok": False, "error": "no single SKILL.md found in the source; "
                    "point at the skill folder itself (or its GitHub tree path)."}
        # Validate under the skill's real name: stage into <tmp>/<name>.
        try:
            frontmatter, _ = parse_frontmatter((root / "SKILL.md").read_text(encoding="utf-8"))
        except Exception as e:
            return {"ok": False, "error": f"invalid SKILL.md: {e}"}
        name = frontmatter.get("name")
        if not isinstance(name, str) or not _NAME_RE.match(name or ""):
            return {"ok": False, "error": f"invalid or missing skill name {name!r}"}
        staged = tmp_path / "staged" / name
        staged.parent.mkdir(parents=True, exist_ok=True)
        if root.resolve() == staged.resolve():
            staged = root
        else:
            shutil.copytree(root, staged, symlinks=True)
        report = validate_skill_dir(str(staged))
        if not report["ok"]:
            return {"ok": False, "error": "skill failed validation", "validation": report}
        base = Path(target_dir).resolve()
        dest = (base / name).resolve()
        if base not in dest.parents:
            return {"ok": False, "error": "install path escapes skills directory."}
        if dest.exists():
            if not overwrite:
                return {"ok": False, "error": f"skill '{name}' already installed; pass overwrite to replace it.",
                        "validation": report}
            shutil.rmtree(dest)
        base.mkdir(parents=True, exist_ok=True)
        shutil.copytree(staged, dest)
        return {"ok": True, "installed": name, "path": str(dest), "validation": report}


def run_skill_script(
    skill: Skill,
    script: str,
    args: Optional[List[str]] = None,
    *,
    timeout: float = 30.0,
) -> Dict[str, Any]:
    """Run one script from a skill's ``scripts/`` folder — nothing else.

    Path-traversal-proof, extension-allowlisted, timeout- and
    output-capped. Approval gating is the caller's job (pc_controller
    treats this like other command execution).
    """
    rel = str(script or "").strip().replace("\\", "/")
    if not rel:
        return {"ok": False, "error": "script path is required (e.g. 'scripts/check.py').", "doNotClaimDone": True}
    if not rel.startswith("scripts/"):
        rel = "scripts/" + rel.lstrip("/")
    base = Path(skill.skill_dir).resolve()
    target = (base / rel).resolve()
    scripts_root = (base / "scripts").resolve()
    if scripts_root not in target.parents:
        return {"ok": False, "error": f"script {script!r} escapes the skill's scripts/ folder.",
                "doNotClaimDone": True}
    if not target.is_file() or target.is_symlink():
        return {"ok": False, "error": f"no such script {rel!r} in skill {skill.name!r}.",
                "available": skill.resources().get("scripts", []), "doNotClaimDone": True}
    ext = target.suffix.lower()
    if ext in (".bat", ".cmd"):
        cmd = [str(target)]
    elif ext in _SCRIPT_INTERPRETERS:
        cmd = _SCRIPT_INTERPRETERS[ext]() + [str(target)]
    else:
        return {"ok": False, "error": f"script type {ext or '(none)'} is not runnable "
                f"(allowed: {sorted(_SCRIPT_INTERPRETERS) + ['.bat', '.cmd']}).", "doNotClaimDone": True}
    clean_args = [str(a) for a in (args or [])][:20]
    bounded_timeout = max(1.0, min(float(timeout or 30.0), 120.0))
    try:
        proc = subprocess.run(
            cmd + clean_args, capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=bounded_timeout, cwd=str(base),
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": f"script timed out after {bounded_timeout:.0f}s.", "doNotClaimDone": True}
    except OSError as e:
        return {"ok": False, "error": f"could not run script: {e}", "doNotClaimDone": True}
    cap = 8000
    return {
        "ok": proc.returncode == 0,
        "exitCode": proc.returncode,
        "script": rel,
        "skill": skill.name,
        "stdout": (proc.stdout or "")[:cap],
        "stderr": (proc.stderr or "")[:cap],
        "truncated": len(proc.stdout or "") > cap or len(proc.stderr or "") > cap,
    }
