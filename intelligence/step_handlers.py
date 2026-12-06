"""Production step handlers for the multi-step planner (roadmap #3, Run 26).

Runs 23-25 built the planner, the calibration feed and goal decomposition —
but ``plan_goal`` still needed the caller to hand-write a handler for every
step, and no production caller did. This module is the missing piece: a
registry that binds every step name the template library can produce to a
real executor, so ``UserIntelligenceEngine.execute_goal(goal)`` runs a plain
goal string end to end with no caller-supplied code.

Safety is the design, not an afterthought:

* **Reads are free, writes are confined.** File handlers only ever touch
  paths under the workspace root (``workspace_manager.get_workspace_paths``);
  a topic that tries to escape it (``../``, an absolute path outside the
  root) is rejected before anything is opened.
* **Organising never moves a file by default.** ``apply_changes`` plans the
  moves and reports them; it only moves files when the registry was built
  with ``allow_mutations=True`` (tests do; production does not). Moving
  files is a destructive action — the approval gate (roadmap #4) owns the
  decision to apply, this module only prepares it. The approved path is
  ``apply_planned_moves`` (Run 27): the dashboard's approve/decline
  decision calls it explicitly with the exact move list the plan produced
  — it re-validates every path, never overwrites, and reports skipped
  moves instead of failing the batch.
* **Downloads are capped** (25 MB, http/https only, into the workspace
  downloads folder) and every network call goes through an injectable
  function, so tests run fully offline.
* **Unknown steps fail honestly.** A step the registry does not know (e.g.
  an LLM-invented step name) raises naming the step — the planner's normal
  retry / substitute / skip / abort then applies instead of a silent pass.

Handlers receive the step's input text. ``TaskPlanner.plan_goal`` threads
earlier steps' results into later steps' input under the marker
``[Previous step results]`` (JSON), so a step can build on what ran before
it — ``extract_facts`` reads the sources ``gather_sources`` found,
``save_file`` writes the draft ``draft_content`` produced, and so on. A
handler run standalone (no prior results) falls back to doing its own
lookup, so every handler is also usable on its own.
"""
import hashlib
import json
import logging
import math
import os
import re
import urllib.parse
import urllib.request
from typing import Any, Callable, Dict, List, Optional

from memory_store import compute_local_vector, cosine_similarity
from workspace_manager import get_workspace_paths, get_workspace_root

logger = logging.getLogger(__name__)

#: Marker ``TaskPlanner.plan_goal`` appends before the JSON of prior step
#: results. Handlers parse the block after it; the planner writes it.
CONTEXT_MARKER = "[Previous step results]"

_MAX_TOPIC_LEN = 200
_MAX_DOWNLOAD_BYTES = 25 * 1024 * 1024
_USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/126.0 Safari/537.36"

_FILE_CATEGORIES = {
    "documents": {".pdf", ".doc", ".docx", ".txt", ".md", ".rtf", ".odt", ".xls", ".xlsx", ".ppt", ".pptx", ".csv"},
    "images": {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".svg", ".heic"},
    "audio": {".mp3", ".wav", ".flac", ".ogg", ".m4a"},
    "video": {".mp4", ".mkv", ".mov", ".avi", ".webm"},
    "archives": {".zip", ".rar", ".7z", ".tar", ".gz"},
    "code": {".py", ".js", ".ts", ".html", ".css", ".json"},
}

# Bare folder words in a goal map to the matching workspace folder, so
# "organize the Downloads folder" means the workspace downloads folder,
# not an arbitrary path on disk.
_FOLDER_ALIASES = {
    "downloads": "attachments_dir",
    "notes": "notes_dir",
    "research": "research_dir",
    "files": "files_dir",
    "generated files": "generated_files_dir",
    "exports": "exports_dir",
    "scripts": "scripts_dir",
    "logs": "logs_dir",
}


def _topic_of(text: Any) -> str:
    """The topic threaded into a step's input: the text after the first
    colon on the first line (``Find sources about: quantum computing``),
    or the whole first line when there is no colon."""
    first = ""
    if isinstance(text, str) and text.strip():
        first = text.strip().splitlines()[0].strip()
    topic = first.split(":", 1)[1].strip() if ":" in first else first
    return topic[:_MAX_TOPIC_LEN]


def _prior_results(text: Any) -> Dict[str, Any]:
    """Parse the ``[Previous step results]`` JSON block the planner appends
    to later steps' input. Unparseable or absent -> {} (the handler then
    falls back to its own lookup)."""
    if not isinstance(text, str) or CONTEXT_MARKER not in text:
        return {}
    tail = text.split(CONTEXT_MARKER, 1)[1].strip()
    try:
        data = json.loads(tail)
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def _prior_step(prior: Dict[str, Any], *names: str) -> Dict[str, Any]:
    """The result dict of the first named prior step, or {} when it did not
    run / returned nothing usable."""
    for name in names:
        value = prior.get(name)
        if isinstance(value, dict):
            return value
    return {}


def _slug(text: str, max_len: int = 60) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")
    return slug[:max_len].strip("-") or "item"


def _unique_path(path: str) -> str:
    """First non-existing sibling: ``notes.md``, ``notes-1.md``, ..."""
    if not os.path.exists(path):
        return path
    base, ext = os.path.splitext(path)
    i = 1
    while os.path.exists(f"{base}-{i}{ext}"):
        i += 1
    return f"{base}-{i}{ext}"


def _category_for(name: str) -> str:
    ext = os.path.splitext(name or "")[1].lower()
    for category, exts in _FILE_CATEGORIES.items():
        if ext in exts:
            return category
    return "other"


def _first_sentence(text: str, max_len: int = 300) -> str:
    clean = (text or "").strip()
    if not clean:
        return ""
    parts = re.split(r"(?<=[.!?])\s+", clean)
    return (parts[0].strip() if parts else clean)[:max_len]


def _compare_sides(text: Any) -> "tuple[str, str]":
    """The two sides of a compare step's input: "Compare A with B — ...",
    "Compare A and B", or a bare "A vs B" topic. Raises naming the
    problem when only one side can be found — a comparison against
    nothing must fail honestly, not silently compare a thing with itself."""
    first = ""
    if isinstance(text, str) and text.strip():
        first = text.strip().splitlines()[0].strip()
    for pattern in (
        # No "vs" in the verb form: the lazy first group would stop at
        # the "VS" inside "VS Code" (see goal_decomposer.py) — "compare A
        # vs B" is covered by the bare-vs pattern below instead.
        r"compare\s+(.+?)\s+(?:with|and|versus)\s+(.+?)\s*(?:—.*)?$",
        r"(?:compare\s+)?(.+?)\s+(?:vs\.?|versus)\s+(.+?)\s*(?:—.*)?$",
        # The present_comparison step's own phrasing: "Present the
        # comparison of A with B".
        r"comparison\s+of\s+(.+?)\s+(?:with|and|vs\.?|versus)\s+(.+?)\s*(?:—.*)?$",
    ):
        m = re.search(pattern, first, re.IGNORECASE)
        if m:
            a = m.group(1).strip().strip(" .!?,\"'")
            b = m.group(2).strip().strip(" .!?,\"'")
            if a and b:
                return a, b
    raise RuntimeError("compare: could not find two sides to compare in the step input")


def _side_tokens(side: str) -> List[str]:
    """Distinctive words of a side name, for matching facts to sides:
    full-name containment first (see ``_fact_side``), these tokens catch
    "Claude Opus is fast" for side "Claude Opus 5.5". Short words are
    dropped — "pro"/"air"/"4" match everything and prove nothing."""
    return [t for t in re.split(r"[^a-z0-9]+", (side or "").lower()) if len(t) >= 4]


# Comparative pronouns that name a side without naming it: in a two-side
# comparison "the former" is always the first-named side and "the latter"
# the second — "the first"/"the second" read the same way. The "the" is
# part of the pattern on purpose: a bare "former" ("former CEO") is not a
# comparison anaphor. A bare "it" has no referent in the frame and is NOT
# here — it stays shared (pinned by test).
_COMPARE_PRONOUNS = (
    (r"\bthe\s+former\b", "a"),
    (r"\bthe\s+latter\b", "b"),
    (r"\bthe\s+first\b", "a"),
    (r"\bthe\s+second\b", "b"),
)


def _fact_side_detail(fact: str, a: str, b: str, source: str = "") -> "tuple[str, str]":
    """Which side a fact belongs to, and *why*: ("a"/"b"/"shared", reason).

    Reason is one of "named" (the fact's own words name one side),
    "both" (it names both sides, or carries both comparative pronouns —
    genuinely about both, never re-examined by a weaker signal),
    "pronoun" (one comparative pronoun), "source" (the source title/URL
    names one side), or "unattributed" (levels 1–3 all silent — the only
    facts the semantic pass in ``_compare_items`` may re-examine).
    Precedence, strongest signal first:

    1. The fact's own words — full-name containment wins, distinctive
       tokens are the fallback (word-boundary based, so a one-letter
       side ("A") never matches the "a" inside "quantum").
    2. Comparative pronouns — "the former"/"the first" name side A,
       "the latter"/"the second" name side B. Only consulted when the
       fact names neither side; both pronouns in one fact mean the fact
       is about both sides, so it stays shared.
    3. The fact's source — the title/URL it was extracted from (Run 35):
       a source that names one side only attributes the fact to that
       side, so "It is fast and cheap." from "Gemini 4 speed" lands on
       side A even though the sentence itself names nothing.

    A level that names both sides ends the search as shared — the fact
    is genuinely about both, and a weaker signal must not overrule it."""
    text = (fact or "").lower()

    def _mentions(haystack: str, side: str, tokens: List[str]) -> bool:
        if re.search(r"\b" + re.escape(side.lower()) + r"\b", haystack):
            return True
        return any(re.search(r"\b" + re.escape(tok) + r"\b", haystack) for tok in tokens)

    def _named(haystack: str) -> str:
        """One side, both sides, or neither — for a piece of text."""
        in_a = _mentions(haystack, a, _side_tokens(a))
        in_b = _mentions(haystack, b, _side_tokens(b))
        if in_a and in_b:
            return "both"
        if in_a:
            return "a"
        if in_b:
            return "b"
        return "neither"

    named = _named(text)
    if named in ("a", "b"):
        return named, "named"
    if named == "both":
        return "shared", "both"

    pronoun_sides = {side for pattern, side in _COMPARE_PRONOUNS if re.search(pattern, text)}
    if len(pronoun_sides) == 1:
        return pronoun_sides.pop(), "pronoun"
    if len(pronoun_sides) > 1:
        return "shared", "both"

    if source:
        sourced = _named(str(source).lower())
        if sourced in ("a", "b"):
            return sourced, "source"
    return "shared", "unattributed"


def _fact_side(fact: str, a: str, b: str, source: str = "") -> str:
    """Which side a fact belongs to: "a", "b", or "shared" — see
    ``_fact_side_detail`` for the precedence. Kept as the thin wrapper
    the unit tests and older callers use; the semantic pass needs the
    reason too, so it calls ``_fact_side_detail`` directly."""
    return _fact_side_detail(fact, a, b, source)[0]


# Semantic side-matching (Run 36): the fourth and weakest level, for
# facts levels 1–3 could not attribute at all. A fact's local vector
# (memory_store.compute_local_vector — the same offline hashed vector
# recall/dedup already use, no API key, no network) is compared against
# each side's profile: the mean vector of that side's already-attributed
# facts. The side NAME is deliberately not in the profile — names are
# level 1's job, and the name vector only dilutes the facts (measured:
# with the name included, "It is fast and cheap." scores 0.41 vs 0.73
# without it, while the noise floor barely moves).
#
# Calibrated on the canned compare vocabulary (thresholds measured, not
# guessed): true wins score sim 0.24–0.73 with margin 0.20–0.68 (1–4
# facts per side); unrelated facts score margin ≤ 0.18 — but similarity
# alone does NOT separate them ("It costs less than the other one."
# reaches sim 0.29 on hash collisions, "Both models handle large files."
# 0.20 against a 4-fact profile), which is why the margin gate and the
# grounded-token guard do the real work and the sim floor only rejects
# near-zero evidence; genuinely ambiguous facts (vocabulary of both
# sides) score margin ≤ 0.08. The two gates sit in those gaps, and the
# guard blocks the remaining failure mode — a high cosine from hash
# collisions alone, with no real shared word ("It costs less..." scores
# 0.29/0.16 against side A on collisions + the "and" trigram inside
# "handle").
# A fact that passes the gates but shares no distinctive word with the
# winner stays shared: a wrong attribution is worse than a shared
# bucket. Stem-only evidence ("carefully" vs "careful") does not pass
# the guard — documented limit, not a fix.
_SEMANTIC_MARGIN = 0.18
_SEMANTIC_MIN_SIM = 0.20


def _side_profile(fact_texts: List[str]) -> Optional[List[float]]:
    """Mean local vector of a side's attributed facts, unit-normalised;
    None when the side has no attributed facts yet (no evidence, so the
    semantic pass must not attribute anything to it)."""
    vecs = [compute_local_vector(t) for t in fact_texts if (t or "").strip()]
    if not vecs:
        return None
    dim = len(vecs[0])
    mean = [sum(v[i] for v in vecs) / len(vecs) for i in range(dim)]
    norm = math.sqrt(sum(x * x for x in mean))
    if norm <= 1e-9:
        return None
    return [x / norm for x in mean]


def _profile_tokens(fact_texts: List[str]) -> set:
    """Distinctive words (len >= 4, same cut as ``_side_tokens``) of a
    side's attributed facts — the grounding vocabulary the semantic
    pass must share at least one word with."""
    tokens: set = set()
    for text in fact_texts:
        tokens.update(t for t in re.split(r"[^a-z0-9]+", (text or "").lower()) if len(t) >= 4)
    return tokens


def _semantic_side(
    fact: str,
    profile_a: Optional[List[float]],
    profile_b: Optional[List[float]],
    tokens_a: set,
    tokens_b: set,
) -> str:
    """Semantic attribution for an unattributed fact: "a", "b", or
    "shared". Assigns to the nearer profile only when all three hold —
    the winner's similarity clears ``_SEMANTIC_MIN_SIM``, it beats the
    loser by at least ``_SEMANTIC_MARGIN``, and the fact shares at
    least one distinctive word with the winner's facts (the guard
    against hash-collision similarity). A missing profile scores 0.0,
    so a side with no attributed facts can never win."""
    vec = compute_local_vector(fact)
    sim_a = cosine_similarity(vec, profile_a) if profile_a else 0.0
    sim_b = cosine_similarity(vec, profile_b) if profile_b else 0.0
    winner, winner_sim, loser_sim = ("a", sim_a, sim_b) if sim_a >= sim_b else ("b", sim_b, sim_a)
    if winner_sim < _SEMANTIC_MIN_SIM or winner_sim - loser_sim < _SEMANTIC_MARGIN:
        return "shared"
    fact_tokens = {t for t in re.split(r"[^a-z0-9]+", (fact or "").lower()) if len(t) >= 4}
    if not fact_tokens & (tokens_a if winner == "a" else tokens_b):
        return "shared"
    return winner


def _safe_filename_from_url(url: str) -> str:
    base = os.path.basename(urllib.parse.urlparse(url).path) or ""
    base = urllib.parse.unquote(base)
    base = re.sub(r"[^A-Za-z0-9._-]+", "_", base).strip("._") or ""
    if not base:
        base = "download_" + hashlib.sha256(url.encode("utf-8")).hexdigest()[:8]
    if "." not in base:
        base += ".bin"
    return base[:120]


def _default_fetch_bytes(url: str) -> bytes:
    """Download a URL with a hard size cap. Raises on failure/oversize —
    a failed download is a step failure, not an empty file."""
    req = urllib.request.Request(url, headers={"User-Agent": _USER_AGENT}, method="GET")
    with urllib.request.urlopen(req, timeout=30) as resp:
        data = resp.read(_MAX_DOWNLOAD_BYTES + 1)
    if len(data) > _MAX_DOWNLOAD_BYTES:
        raise RuntimeError(f"download exceeds {_MAX_DOWNLOAD_BYTES // (1024 * 1024)} MB cap: {url}")
    return data


def _default_search_fn(settings_getter: Optional[Callable[[], Any]]) -> Callable[[str], Dict[str, Any]]:
    """Search with the user's configured keys when present, free fallback
    otherwise (``research_helper.web_search`` mode ``auto`` already does
    Tavily -> Gemini grounding -> DuckDuckGo/Wikipedia)."""

    def search(topic: str) -> Dict[str, Any]:
        from research_helper import web_search

        settings = settings_getter() if settings_getter else None
        tavily_key = str(getattr(settings, "tavily_api_key", "") or "").strip()
        gemini_key = str(getattr(settings, "api_key", "") or "").strip()
        return web_search(topic, mode="auto", tavily_api_key=tavily_key, gemini_api_key=gemini_key, max_results=6)

    return search


class StepHandlerRegistry:
    """Binds planner step names to real executors.

    ``store`` is the memory store (summarise material) or None;
    ``workspace_root`` confines every file the handlers touch;
    ``search_fn``/``fetch_fn`` are injectable so tests run offline;
    ``allow_mutations`` gates the one destructive handler
    (``apply_changes`` moves files only when True).
    """

    def __init__(
        self,
        store: Any = None,
        workspace_root: Optional[str] = None,
        search_fn: Optional[Callable[[str], Dict[str, Any]]] = None,
        fetch_fn: Optional[Callable[[str], bytes]] = None,
        allow_mutations: bool = False,
        settings_getter: Optional[Callable[[], Any]] = None,
    ):
        self.store = store
        self.root = os.path.abspath(workspace_root) if workspace_root else get_workspace_root()
        self.paths = get_workspace_paths(self.root)
        self.search_fn = search_fn or _default_search_fn(settings_getter)
        self.fetch_fn = fetch_fn or _default_fetch_bytes
        self.allow_mutations = bool(allow_mutations)
        self.stats: Dict[str, int] = {"handled": 0, "unknown": 0}
        self.by_step: Dict[str, int] = {}
        self._handlers: Dict[str, Callable[[str], Dict[str, Any]]] = {
            "gather_sources": self._gather_sources,
            "extract_facts": self._extract_facts,
            "write_summary": self._write_summary,
            "compare_items": self._compare_items,
            "present_comparison": self._present_comparison,
            "collect_material": self._collect_material,
            "extract_key_points": self._extract_key_points,
            "present_summary": self._present_summary,
            "resolve_source": self._resolve_source,
            "download": self._download,
            "verify_download": self._verify_download,
            "outline_content": self._outline_content,
            "draft_content": self._draft_content,
            "save_file": self._save_file,
            "verify_file": self._verify_file,
            "scan_target": self._scan_target,
            "group_items": self._group_items,
            "apply_changes": self._apply_changes,
            "verify_result": self._verify_result,
        }

    def get_stats(self) -> Dict[str, Any]:
        return {
            "handled": self.stats["handled"],
            "unknown": self.stats["unknown"],
            "byStep": dict(self.by_step),
            "allowMutations": self.allow_mutations,
            "workspaceRoot": self.root,
        }

    def apply_planned_moves(self, moves: Any, target: str) -> Dict[str, Any]:
        """Apply a move list exactly as ``_apply_changes`` planned it
        (Run 27 — the approved path for organise goals).

        This is the ONLY way production moves files: the caller is the
        approval decision (dashboard approve, or ``full_access`` auto-apply
        in ``app.py``), never the planner itself — ``_apply_changes`` stays
        a dry run in production. Every move is re-validated here, because
        the list was planned earlier and the disk may have changed since:

        * the target and every ``from``/``to`` must stay under the
          workspace root (a planned list that escapes it is refused
          move-by-move, never applied blind);
        * a missing source is skipped, not fatal — the rest still move;
        * an existing destination is NEVER overwritten — the move is
          skipped and reported, so an approve can never clobber a file
          the user put there after the plan ran.

        Returns ``{"applied": True, "target", "appliedMoves": [...],
        "skippedMoves": [{"from", "to", "category", "reason"}]}``. Raises
        only when the call itself is malformed (not a list, target outside
        the root) — per-move problems are skips, not exceptions.
        """
        if not isinstance(moves, list):
            raise RuntimeError("apply_planned_moves: 'moves' must be a list")
        target = os.path.abspath(str(target or ""))
        if not self._is_under(target):
            raise RuntimeError(f"target '{target}' is outside the workspace root — refusing to apply moves")
        applied: List[Dict[str, str]] = []
        skipped: List[Dict[str, str]] = []
        for move in moves:
            if not isinstance(move, dict):
                skipped.append({"from": "", "to": "", "category": "", "reason": "move is not an object"})
                continue
            src = os.path.abspath(str(move.get("from") or ""))
            dst = os.path.abspath(str(move.get("to") or ""))
            category = str(move.get("category") or "")
            entry = {"from": src, "to": dst, "category": category}
            if not self._is_under(src) or not self._is_under(dst):
                skipped.append({**entry, "reason": "path escapes the workspace root"})
                continue
            if not os.path.isfile(src):
                skipped.append({**entry, "reason": "source file is missing"})
                continue
            if os.path.exists(dst):
                skipped.append({**entry, "reason": "destination already exists — refusing to overwrite"})
                continue
            try:
                os.makedirs(os.path.dirname(dst), exist_ok=True)
                os.rename(src, dst)
                applied.append(entry)
            except OSError as e:
                logger.warning("step_handlers: approved move failed %s -> %s: %s", src, dst, e)
                skipped.append({**entry, "reason": f"move failed: {e}"})
        return {"applied": True, "target": target, "appliedMoves": applied, "skippedMoves": skipped}

    def _is_under(self, path: str) -> bool:
        """True when ``path`` is inside the workspace root. Cross-drive
        paths make ``commonpath`` raise — that is an escape, not a crash."""
        try:
            return os.path.commonpath([os.path.abspath(path), self.root]) == self.root
        except ValueError:
            return False

    # ---- dispatch ----

    def default_handler(self, step_name: str, text: str) -> Dict[str, Any]:
        """``plan_goal``'s ``default_handler(step_name, text)``: run the
        registered executor, or raise naming an unknown step."""
        fn = self._handlers.get(step_name)
        if fn is None:
            self.stats["unknown"] += 1
            raise RuntimeError(
                f"no handler registered for step '{step_name}' — "
                "the goal decomposer produced a step this registry cannot run"
            )
        result = fn(text)
        if not isinstance(result, dict):
            raise RuntimeError(f"handler for step '{step_name}' returned a non-dict result")
        self.stats["handled"] += 1
        self.by_step[step_name] = self.by_step.get(step_name, 0) + 1
        return result

    def handlers(self) -> Dict[str, Callable[[str], Dict[str, Any]]]:
        """Named handlers for callers that bind steps by name."""

        def _bind(name: str) -> Callable[[str], Dict[str, Any]]:
            def fn(text: str) -> Dict[str, Any]:
                return self.default_handler(name, text)

            return fn

        return {name: _bind(name) for name in self._handlers}

    # ---- path safety ----

    def _under_root(self, *parts: str) -> str:
        path = os.path.abspath(os.path.join(self.root, *parts))
        if os.path.commonpath([path, self.root]) != self.root:
            raise RuntimeError(f"path escapes the workspace root: {path}")
        return path

    def _resolve_target_dir(self, topic: str) -> str:
        """A goal's folder, resolved inside the workspace root only."""
        clean = (topic or "").strip()
        if not clean:
            raise RuntimeError("organise: no folder named in the goal")
        key = clean.lower()
        for alias, path_key in _FOLDER_ALIASES.items():
            if alias in key:
                return self.paths[path_key]
        path = os.path.abspath(clean) if os.path.isabs(clean) else os.path.abspath(os.path.join(self.root, clean))
        if os.path.commonpath([path, self.root]) != self.root:
            raise RuntimeError(f"folder '{clean}' is outside the workspace root — refusing to touch it")
        return path

    # ---- research shape ----

    def _gather_sources(self, text: str) -> Dict[str, Any]:
        topic = _topic_of(text)
        if not topic:
            raise RuntimeError("gather_sources: no topic in the step input")
        res = self.search_fn(topic)
        if not isinstance(res, dict) or not res.get("ok"):
            raise RuntimeError(f"web search failed for '{topic}': {(res or {}).get('error') or 'unknown error'}")
        sources: List[Dict[str, str]] = []
        for item in (res.get("results") or [])[:6]:
            if isinstance(item, dict):
                sources.append(
                    {
                        "title": str(item.get("title") or "")[:180],
                        "url": str(item.get("url") or ""),
                        "excerpt": str(item.get("content") or "")[:420],
                    }
                )
        if res.get("answer"):
            sources.append({"title": "Search answer", "url": "", "excerpt": str(res["answer"])[:420]})
        if not sources:
            raise RuntimeError(f"no sources found for '{topic}'")
        return {
            "confidence": 0.85 if len(sources) >= 3 else 0.6,
            "query": topic,
            "provider": res.get("provider"),
            "sources": sources,
            "sourceCount": len(sources),
        }

    def _extract_facts(self, text: str) -> Dict[str, Any]:
        topic = _topic_of(text)
        prior = _prior_results(text)
        sources: List[Dict[str, Any]] = []
        for step in ("gather_sources", "collect_material"):
            prev = prior.get(step)
            if isinstance(prev, dict):
                for item in (prev.get("sources") or prev.get("material") or [])[:5]:
                    if isinstance(item, dict):
                        sources.append(item)
        if not sources:
            # Standalone: gather the material ourselves instead of failing
            # on a missing prior step.
            sources = self._gather_sources(text)["sources"]
        facts = []
        for item in sources[:5]:
            excerpt = (item.get("excerpt") or item.get("content") or "").strip()
            sentence = _first_sentence(excerpt)
            if sentence:
                facts.append({"fact": sentence, "source": str(item.get("title") or item.get("url") or "")[:180]})
        if not facts:
            raise RuntimeError(f"no usable facts found for '{topic}'")
        return {"confidence": 0.75, "topic": topic, "facts": facts, "factCount": len(facts)}

    def _write_summary(self, text: str) -> Dict[str, Any]:
        topic = _topic_of(text)
        prior = _prior_results(text)
        facts: List[str] = []
        for item in _prior_step(prior, "extract_facts").get("facts", []) or []:
            if isinstance(item, dict) and item.get("fact"):
                facts.append(str(item["fact"]))
        if not facts:
            facts = [f["fact"] for f in self._extract_facts(text)["facts"]]
        lines = [f"Summary: {topic}", ""] + [f"- {fact}" for fact in facts[:6]]
        return {"confidence": 0.7, "topic": topic, "summary": "\n".join(lines)[:2000], "factCount": len(facts)}

    # ---- compare shape ----

    def _compare_items(self, text: str) -> Dict[str, Any]:
        """Sort the gathered facts by side: each fact from ``extract_facts``
        goes to side A, side B, or "shared" — see ``_fact_side`` for the
        precedence (the fact's own words, then comparative pronouns, then
        the source title it was extracted from), plus a fourth, semantic
        level (Run 36): a fact none of those could attribute is compared
        by local vector against each side's already-attributed facts —
        so "It is fast and cheap." from a neutral source lands on side A
        because it shares side A's vocabulary, while a fact naming both
        sides, or sharing nothing distinctive, honestly stays shared.
        Standalone (no prior facts) it gathers the facts itself, like
        ``_extract_facts`` does.
        Confidence is lower when one side has nothing to say — a one-sided
        comparison is a weak result and the plan report should flag it."""
        a, b = _compare_sides(text)
        prior = _prior_results(text)
        facts = _prior_step(prior, "extract_facts").get("facts", []) or []
        if not facts:
            facts = self._extract_facts(text)["facts"]
        side_a: List[Dict[str, Any]] = []
        side_b: List[Dict[str, Any]] = []
        shared: List[Dict[str, Any]] = []
        unattributed: List[Dict[str, Any]] = []
        for item in facts:
            if not isinstance(item, dict) or not item.get("fact"):
                continue
            record = {"fact": str(item["fact"]), "source": str(item.get("source") or "")[:180]}
            side, reason = _fact_side_detail(record["fact"], a, b, record["source"])
            if reason == "unattributed":
                unattributed.append(record)
            else:
                {"a": side_a, "b": side_b, "shared": shared}[side].append(record)
        if unattributed:
            # Profiles are built from the facts levels 1–3 already
            # attributed — the semantic pass only runs when there is
            # evidence to match against, and a fact both levels named
            # ("both") never reaches this pass.
            profile_a = _side_profile([f["fact"] for f in side_a])
            profile_b = _side_profile([f["fact"] for f in side_b])
            tokens_a = _profile_tokens([f["fact"] for f in side_a])
            tokens_b = _profile_tokens([f["fact"] for f in side_b])
            for record in unattributed:
                side = _semantic_side(record["fact"], profile_a, profile_b, tokens_a, tokens_b)
                {"a": side_a, "b": side_b, "shared": shared}[side].append(record)
        return {
            "confidence": 0.7 if side_a and side_b else 0.5,
            "topic": f"{a} vs {b}",
            "sideA": a,
            "sideB": b,
            "sideAFacts": side_a,
            "sideBFacts": side_b,
            "sharedFacts": shared,
            "sideACount": len(side_a),
            "sideBCount": len(side_b),
            "sharedCount": len(shared),
        }

    def _present_comparison(self, text: str) -> Dict[str, Any]:
        """Render the comparison as readable text: one section per side,
        then the shared facts. Standalone it runs ``_compare_items``
        itself, so it is usable on its own like the other presenters."""
        a, b = _compare_sides(text)
        prior = _prior_results(text)
        compared = _prior_step(prior, "compare_items")
        if not compared:
            compared = self._compare_items(text)
        sections = [f"Comparison: {a} vs {b}", ""]

        def _block(heading: str, facts: Any) -> None:
            items = [f for f in (facts or []) if isinstance(f, dict) and f.get("fact")]
            if not items:
                return
            sections.append(f"{heading}:")
            sections.extend(f"- {f['fact']}" for f in items)
            sections.append("")

        _block(a, compared.get("sideAFacts"))
        _block(b, compared.get("sideBFacts"))
        _block("Both", compared.get("sharedFacts"))
        summary = "\n".join(sections).strip()
        return {
            "confidence": 0.7,
            "topic": f"{a} vs {b}",
            "summary": summary[:2000],
            "sideACount": compared.get("sideACount") or 0,
            "sideBCount": compared.get("sideBCount") or 0,
            "sharedCount": compared.get("sharedCount") or 0,
        }

    # ---- summarise shape ----

    def _collect_material(self, text: str) -> Dict[str, Any]:
        topic = _topic_of(text)
        if not topic:
            raise RuntimeError("collect_material: no topic in the step input")
        material: List[Dict[str, str]] = []
        if self.store is not None:
            try:
                for mem in self.store.search_memories(topic, limit=5) or []:
                    material.append(
                        {
                            "kind": "memory",
                            "title": str(mem.get("category") or ""),
                            "excerpt": str(mem.get("content") or "")[:500],
                        }
                    )
            except Exception as e:
                # A broken store must not kill the plan — the web fallback
                # below still has a chance.
                logger.warning("step_handlers: memory search failed: %s", e)
        if not material:
            gathered = self._gather_sources(text)
            for item in gathered["sources"]:
                material.append({"kind": "web", "title": item.get("title") or "", "excerpt": item.get("excerpt") or ""})
        if not material:
            raise RuntimeError(f"no material found for '{topic}'")
        return {
            "confidence": 0.8 if material[0]["kind"] == "memory" else 0.65,
            "topic": topic,
            "material": material,
            "materialCount": len(material),
        }

    def _extract_key_points(self, text: str) -> Dict[str, Any]:
        topic = _topic_of(text)
        prior = _prior_results(text)
        material: List[Dict[str, Any]] = []
        for item in _prior_step(prior, "collect_material").get("material", []) or []:
            if isinstance(item, dict):
                material.append(item)
        if not material:
            material = self._collect_material(text)["material"]
        points: List[str] = []
        seen = set()
        for item in material:
            excerpt = (item.get("excerpt") or "").strip()
            if not excerpt:
                continue
            for sentence in re.split(r"(?<=[.!?])\s+", excerpt):
                clean = sentence.strip()
                if len(clean) >= 20 and clean.lower() not in seen:
                    seen.add(clean.lower())
                    points.append(clean[:280])
                if len(points) >= 6:
                    break
            if len(points) >= 6:
                break
        if not points:
            raise RuntimeError(f"no key points could be extracted for '{topic}'")
        return {"confidence": 0.7, "topic": topic, "keyPoints": points, "pointCount": len(points)}

    def _present_summary(self, text: str) -> Dict[str, Any]:
        topic = _topic_of(text)
        prior = _prior_results(text)
        points = [p for p in _prior_step(prior, "extract_key_points").get("keyPoints", []) or [] if isinstance(p, str)]
        if not points:
            points = self._extract_key_points(text)["keyPoints"]
        summary = f"Summary: {topic}\n\n" + "\n".join(f"- {point}" for point in points)
        return {"confidence": 0.7, "topic": topic, "summary": summary[:2000], "pointCount": len(points)}

    # ---- download shape ----

    def _resolve_source(self, text: str) -> Dict[str, Any]:
        topic = _topic_of(text)
        if not topic:
            raise RuntimeError("resolve_source: no topic in the step input")
        if topic.startswith(("http://", "https://")):
            return {"confidence": 0.9, "query": topic, "url": topic}
        res = self.search_fn(topic)
        if not isinstance(res, dict) or not res.get("ok"):
            raise RuntimeError(f"web search failed for '{topic}': {(res or {}).get('error') or 'unknown error'}")
        for item in res.get("results") or []:
            url = str(item.get("url") or "") if isinstance(item, dict) else ""
            if url.startswith(("http://", "https://")):
                return {"confidence": 0.8, "query": topic, "url": url, "title": str(item.get("title") or "")[:180]}
        raise RuntimeError(f"no downloadable source found for '{topic}'")

    def _download(self, text: str) -> Dict[str, Any]:
        topic = _topic_of(text)
        prior = _prior_results(text)
        url = str(_prior_step(prior, "resolve_source").get("url") or "")
        if not url and topic.startswith(("http://", "https://")):
            url = topic
        if not url:
            raise RuntimeError("download: no URL from resolve_source or the goal")
        data = self.fetch_fn(url)
        if not isinstance(data, (bytes, bytearray)) or not data:
            raise RuntimeError(f"download returned no data for {url}")
        dest_dir = self.paths["attachments_dir"]
        os.makedirs(dest_dir, exist_ok=True)
        dest = _unique_path(os.path.join(dest_dir, _safe_filename_from_url(url)))
        with open(dest, "wb") as fh:
            fh.write(bytes(data))
        return {
            "confidence": 0.85,
            "url": url,
            "path": dest,
            "fileName": os.path.basename(dest),
            "bytes": len(data),
        }

    def _verify_download(self, text: str) -> Dict[str, Any]:
        prior = _prior_results(text)
        path = str(_prior_step(prior, "download").get("path") or "")
        if not path:
            raise RuntimeError("verify_download: no download path from the previous step")
        if not os.path.isfile(path):
            raise RuntimeError(f"downloaded file is missing: {path}")
        size = os.path.getsize(path)
        if size <= 0:
            raise RuntimeError(f"downloaded file is empty: {path}")
        return {"confidence": 0.9, "path": path, "bytes": size, "verified": True}

    # ---- write shape ----

    def _outline_content(self, text: str) -> Dict[str, Any]:
        topic = _topic_of(text)
        if not topic:
            raise RuntimeError("outline_content: no topic in the step input")
        outline = ["Introduction", f"{topic} — the essentials", "Key details", "What to do next", "Conclusion"]
        return {"confidence": 0.6, "topic": topic, "outline": outline}

    def _draft_content(self, text: str) -> Dict[str, Any]:
        topic = _topic_of(text)
        prior = _prior_results(text)
        outline = _prior_step(prior, "outline_content").get("outline") or []
        if not outline:
            outline = self._outline_content(text)["outline"]
        sections = [f"## {heading}\n\n{heading} — {topic}." for heading in outline if isinstance(heading, str)]
        content = f"# {topic}\n\n" + "\n\n".join(sections) + "\n"
        # Deliberately low confidence: a skeleton is a starting point, not
        # a finished draft — the orchestrator escalates it to the LLM when
        # one is configured, and the plan report flags it as low.
        return {
            "confidence": 0.5,
            "topic": topic,
            "content": content,
            "note": "Skeleton draft — flesh out each section (or let the LLM draft it when configured).",
        }

    def _save_file(self, text: str) -> Dict[str, Any]:
        topic = _topic_of(text)
        prior = _prior_results(text)
        content = str(_prior_step(prior, "draft_content").get("content") or "")
        if not content:
            content = self._draft_content(text)["content"]
        notes_dir = self.paths["notes_dir"]
        os.makedirs(notes_dir, exist_ok=True)
        dest = _unique_path(os.path.join(notes_dir, _slug(topic) + ".md"))
        with open(dest, "w", encoding="utf-8") as fh:
            fh.write(content)
        return {
            "confidence": 0.85,
            "topic": topic,
            "path": dest,
            "fileName": os.path.basename(dest),
            "bytes": len(content.encode("utf-8")),
        }

    def _verify_file(self, text: str) -> Dict[str, Any]:
        prior = _prior_results(text)
        path = str(_prior_step(prior, "save_file").get("path") or "")
        if not path:
            raise RuntimeError("verify_file: no saved path from the previous step")
        if not os.path.isfile(path):
            raise RuntimeError(f"saved file is missing: {path}")
        with open(path, encoding="utf-8", errors="ignore") as fh:
            preview = fh.read(4096)
        if not preview.strip():
            raise RuntimeError(f"saved file is empty: {path}")
        return {"confidence": 0.9, "path": path, "bytes": os.path.getsize(path), "preview": preview[:200], "verified": True}

    # ---- organise shape ----

    def _scan_target(self, text: str) -> Dict[str, Any]:
        topic = _topic_of(text)
        target = self._resolve_target_dir(topic)
        if not os.path.isdir(target):
            raise RuntimeError(f"folder not found: {target}")
        entries = []
        for name in sorted(os.listdir(target)):
            path = os.path.join(target, name)
            try:
                entries.append(
                    {
                        "name": name,
                        "isDir": os.path.isdir(path),
                        "bytes": os.path.getsize(path) if os.path.isfile(path) else 0,
                    }
                )
            except OSError:
                continue
        return {"confidence": 0.85, "topic": topic, "path": target, "entries": entries, "entryCount": len(entries)}

    def _group_items(self, text: str) -> Dict[str, Any]:
        topic = _topic_of(text)
        prior = _prior_results(text)
        entries = [e for e in _prior_step(prior, "scan_target").get("entries", []) or [] if isinstance(e, dict)]
        if not entries:
            entries = self._scan_target(text)["entries"]
        groups: Dict[str, List[str]] = {}
        for entry in entries:
            name = str(entry.get("name") or "")
            if not name:
                continue
            category = "folders" if entry.get("isDir") else _category_for(name)
            groups.setdefault(category, []).append(name)
        groups = {key: sorted(names) for key, names in sorted(groups.items()) if names}
        return {
            "confidence": 0.75,
            "topic": topic,
            "groups": groups,
            "groupCount": len(groups),
            "itemCount": sum(len(names) for names in groups.values()),
        }

    def _apply_changes(self, text: str) -> Dict[str, Any]:
        topic = _topic_of(text)
        prior = _prior_results(text)
        groups = _prior_step(prior, "group_items").get("groups") or {}
        target = str(_prior_step(prior, "scan_target").get("path") or "")
        if not groups:
            groups = self._group_items(text)["groups"]
        if not target:
            target = self._scan_target(text)["path"]
        moves = []
        for category, names in sorted(groups.items()):
            if category == "folders":
                continue
            for name in names:
                moves.append(
                    {"from": os.path.join(target, name), "to": os.path.join(target, category, name), "category": category}
                )
        applied: List[Dict[str, str]] = []
        if self.allow_mutations:
            for move in moves:
                try:
                    os.makedirs(os.path.dirname(move["to"]), exist_ok=True)
                    if os.path.isfile(move["from"]):
                        os.rename(move["from"], move["to"])
                        applied.append(move)
                except OSError as e:
                    logger.warning("step_handlers: move failed %s -> %s: %s", move["from"], move["to"], e)
        return {
            "confidence": 0.8 if self.allow_mutations else 0.7,
            "topic": topic,
            "path": target,
            "plannedMoves": moves,
            "appliedMoves": applied,
            "applied": self.allow_mutations,
            "note": None
            if self.allow_mutations
            else "Dry run — moves planned but not applied (file moves need approval); re-run with allow_mutations=True to apply.",
        }

    def _verify_result(self, text: str) -> Dict[str, Any]:
        prior = _prior_results(text)
        applied_info = _prior_step(prior, "apply_changes")
        target = str(applied_info.get("path") or _prior_step(prior, "scan_target").get("path") or "")
        if not target:
            target = self._scan_target(text)["path"]
        planned = [m for m in applied_info.get("plannedMoves", []) or [] if isinstance(m, dict)]
        if applied_info.get("applied"):
            missing = [m["to"] for m in applied_info.get("appliedMoves", []) or [] if not os.path.isfile(str(m.get("to") or ""))]
            if missing:
                raise RuntimeError(f"organised files missing after apply: {missing[:3]}")
            return {
                "confidence": 0.85,
                "path": target,
                "verified": True,
                "checkedMoves": len(applied_info.get("appliedMoves", []) or []),
            }
        gone = [m["from"] for m in planned if not os.path.isfile(str(m.get("from") or ""))]
        if gone:
            raise RuntimeError(f"planned source files disappeared before apply: {gone[:3]}")
        return {
            "confidence": 0.8,
            "path": target,
            "verified": True,
            "plannedMoves": len(planned),
            "note": "Dry run verified — sources still in place, nothing moved yet.",
        }
