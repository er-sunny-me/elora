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

from src.memory.memory_store import compute_gemini_embedding, compute_local_vector, cosine_similarity
from src.core.workspace_manager import get_workspace_paths, get_workspace_root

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
# the second. But a pointer only points at a side when it is USED as one
# — the word around it decides (Run 39). "The first step is to install
# it." is a step in a sequence, not side A; "The former CEO praised the
# tool." is a job title, not side A. So a pointer counts only when it is
# followed by a verb ("The former is faster.", "The latter writes careful
# code." — the pointer is the subject) or by a noun that names the side
# itself ("The first one wins.", "The second model is safer."), or when
# it is the object of a comparison ("faster than the latter"). A verb
# the list does not know still counts when the sentence's shape proves
# the subject: the word after the pointer takes "the other" / "the
# latter" as its object ("The latter outshines the other." — Run 41),
# or takes it through one preposition ("The former contrasts with the
# latter." — Run 52).
# Up to two adverbs may sit between pointer and follower ("The latter
# clearly outshines the other." — Run 42); they are skipped, never
# read as the follower.
# Anything else after the pointer — a step, a stage, a role — means the
# pointer is not pointing at a side, and the fact falls through to the
# source level and then to the semantic pass. Unknown followers fail
# closed (shared): a wrong attribution is worse than a shared bucket
# (Run 36).
# "the first"/"the second" additionally need comparative context (see
# ``_has_comparative_context`` below) — without a marker they are steps
# in a list even when followed by a verb ("The first writes careful
# code." has no marker, so it stays shared). The "the" is part of every
# pattern on purpose: a bare "former" ("former CEO") is not a comparison
# anaphor. A bare "it" has no referent in the frame and is NOT here — it
# stays shared (pinned by test).
_COMPARE_PRONOUNS = (
    (r"\bthe\s+former\b", "a"),
    (r"\bthe\s+latter\b", "b"),
)

# Ordinal pronouns: same reading as above, but gated on comparative
# context — without a marker these are just steps in a list.
_COMPARE_ORDINALS = (
    (r"\bthe\s+first\b", "a"),
    (r"\bthe\s+second\b", "b"),
)

# Verbs that may follow a comparative pointer when the pointer really is
# the subject ("The former is faster.", "The latter writes careful
# code."). Base forms — ``_word_stems`` derives the inflected ones
# ("writes" -> "write", "tries" -> "try", "outperformed" ->
# "outperform"), and the irregular pasts are listed as-is because no
# rule derives them ("won", "built"). A verb this list does not know
# fails closed: the pointer does not fire and the fact falls through to
# the source/semantic levels, which may still rescue it on content.
_POINTER_VERBS = frozenset({
    # auxiliaries / copulas
    "is", "was", "are", "were", "be", "been", "being", "has", "have",
    "had", "does", "do", "did", "will", "would", "can", "could", "shall",
    "should", "may", "might", "must",
    # linking / state verbs
    "seem", "appear", "remain", "become", "look", "feel", "sound",
    "prove", "stand", "fall", "grow", "last", "turn", "get", "go",
    "come", "make", "take", "give", "see", "know", "think", "say",
    # action verbs common in tool/agent comparisons
    "write", "support", "handle", "cost", "run", "offer", "provide",
    "use", "work", "beat", "win", "outperform", "prefer", "deliver",
    "include", "show", "help", "let", "allow", "require", "need", "want",
    "set", "put", "keep", "leave", "start", "end", "open", "close",
    "load", "save", "send", "receive", "build", "create", "generate",
    "produce", "store", "read", "speak", "answer", "respond",
    "understand", "learn", "remember", "move", "change", "improve",
    "reduce", "increase", "add", "remove", "fix", "break", "fail",
    "succeed", "try", "choose", "pick", "select", "compare", "match",
    "rely", "depend", "focus", "excel", "shine", "lag", "trail", "lead",
    "dominate", "charge", "ship", "launch", "update", "integrate",
    "connect", "process", "compute", "calculate", "search", "find",
    "return", "output", "accept", "reject", "enable", "disable",
    "switch", "follow", "precede", "replace", "review", "praise",
    "criticize", "recommend", "suggest", "claim", "report", "note",
    "mention", "describe", "explain", "cover", "test", "measure",
    "benchmark", "score", "rank", "perform", "execute", "deploy",
    "install", "configure", "manage", "organize", "automate",
    "summarize", "translate", "code", "debug", "refactor", "compile",
    "render", "stream", "play", "record", "edit", "publish", "share",
    "sync", "backup", "restore", "encrypt", "authenticate", "authorize",
    "log", "monitor", "alert", "notify", "schedule", "plan", "track",
    "analyze", "predict", "classify", "detect", "recognize",
    "transcribe", "synthesize", "input", "call", "ask", "tell", "hold",
    "carry", "bring", "reach", "serve", "drive", "power", "release",
    "announce", "introduce", "stop", "pause", "resume", "continue",
    "finish", "complete", "begin", "arrive", "enter", "exit", "join",
    "exist", "belong", "contain", "consist", "comprise", "involve",
    "feature", "boast", "lack", "miss", "gain", "earn", "spend", "pay",
    "sell", "buy",
    # irregular pasts (no stemming rule derives these)
    "won", "took", "made", "gave", "saw", "knew", "chose", "built",
    "wrote", "spoke", "ran", "came", "went", "got", "left", "kept",
    "brought", "began", "found", "held", "meant", "showed", "paid",
    "spent", "sold", "told", "thought", "became", "grew", "fell",
    "stood", "lost", "sent", "drove", "broke", "rose", "shook", "sang",
    "sank", "sat", "shut", "stole", "stuck", "struck", "swept", "swam",
    "swung", "taught", "tore", "threw", "understood", "woke", "wore",
})

# Nouns that may follow a comparative pointer when the noun names the
# side itself: "The first one wins.", "The second model is safer."
# Deliberately whole-thing nouns only — a part ("feature", "function")
# or a role ("CEO", "founder", "team") after the pointer is the
# adjective use ("the former CEO"), not a side. Plurals are covered by
# ``_word_stems`` ("models" -> "model"). A noun follower is weaker
# evidence than a verb one, so for "the former"/"the latter" it only
# counts with comparative context (see ``_pointer_role``); ordinals
# are context-gated anyway.
_POINTER_NOUNS = frozenset({
    "one", "model", "tool", "version", "system", "approach", "option",
    "choice", "product", "service", "framework", "library", "app",
    "release", "build", "edition", "variant", "implementation",
    "solution", "platform", "engine", "agent", "assistant", "bot",
    "program", "software", "api", "interface", "editor", "browser",
    "plugin", "extension", "package", "algorithm", "network", "database",
    "server", "client", "device", "phone", "laptop", "computer",
    "machine", "provider", "chatbot", "ide",
})

# Words before a pointer that make it the object of a comparison:
# "faster than the latter", "unlike the former", "compared with the
# latter". Checked against the last two words before the match, so
# "compared with" and "in contrast to" are caught too. An object
# pointer never attributes a fact on its own — it only says the other
# side is involved as well (see ``_fact_side_detail``): "It is cheap,
# unlike the latter." is about "it", not about side B.
_POINTER_PRECEDERS = frozenset({
    "than", "versus", "vs", "unlike", "against", "beside", "compared",
    "contrast", "opposed",
})

# Multi-word contrast phrases (Run 64): the same phrases the preceder
# check and the forward skip already name (Runs 46-52), named once
# here so the parenthetical skip, the preceder check and the forward
# skip cannot drift apart — a phrase added to one and not the others
# would leave a residual in exactly one position. The three-word
# phrases are the substitution / preference / contrast family ("in
# place of", "in lieu of", "in preference to", "in favour/favor of",
# "as opposed to", "in contrast to/with", "in comparison to/with");
# the two-word phrases are the ones whose first word is already a
# preceder ("compared with/to") or whose pair the preceder check
# already names ("instead of" — Run 58). Lists, not tuples, so the
# ``words[-3:] in ...`` / ``words[0:3] in ...`` checks below keep
# working unchanged.
_POINTER_CONTRAST_PHRASES_3 = (
    ["in", "place", "of"],
    ["in", "lieu", "of"],
    ["in", "preference", "to"],
    ["in", "favour", "of"],
    ["in", "favor", "of"],
    ["as", "opposed", "to"],
    ["in", "contrast", "to"],
    ["in", "contrast", "with"],
    ["in", "comparison", "to"],
    ["in", "comparison", "with"],
)
_POINTER_CONTRAST_PHRASES_2 = (
    ["compared", "with"],
    ["compared", "to"],
    ["instead", "of"],
)

# Prepositions through which a comparison verb takes its object
# (Run 52): "contrasts with the latter", "differs from the latter",
# "competes against the latter", "compares to the latter". A pointer
# immediately after one of these — with any word before it — is the
# object of the clause before it, not the subject of the clause after
# it ("The former contrasts with the latter wins." — the latter is
# the object, "wins" belongs to the former). The word before the
# preposition is deliberately NOT checked: the verb list cannot know
# every verb (Run 41), so the shape [word, preposition, pointer] is
# the signal, the same way [verb, "the", pointer] is for a direct
# object. "to" is in the set even though it also heads fronted
# datives ("To the latter belongs the prize."): that reading needs
# the preposition to be the FIRST word before the pointer, and the
# rule below requires two words before it, so the fronted dative
# still reads its verb — and a fronted dative with a leading word
# ("And to the latter belongs the prize.") is rescued by the
# ``_FRONTED_DATIVE_LEADERS`` guard in the rule itself (Run 53).
_POINTER_PREPOSITIONS = frozenset({"with", "from", "against", "to"})

# Words that can head a clause before a fronted "to" dative (Run 53):
# conjunctions and discourse adverbs — "And to the latter belongs
# the prize.", "However, to the latter belongs the prize.", "Only
# to the latter belongs the prize." A verb phrase cannot end in one
# of these, so [leader, "to", pointer] can never be the object of
# the clause before it — the "to" heads a new clause whose fronted
# dative is the pointer. Run 54: the same leaders guard a fronted
# "with" phrase too ("And with the latter comes the prize.") — but
# only together with the follower check in
# ``_is_fronted_accompaniment``: a leader alone would rescue a
# genuine object, and a parenthetical "with" phrase ("It is cheap,
# with the latter close behind.") still stays shared, the Run 52
# repair — it has no leader before "with" at all.
_FRONTED_DATIVE_LEADERS = frozenset({
    "and", "but", "so", "then", "also", "yet", "however", "still",
    "now", "well", "even", "just", "only",
})

# Words that head a subordinate clause before a comparative pointer
# (Run 58): "that the latter wins", "before the latter starts",
# "because the latter fails", "whether the latter wins". A
# complementizer or subordinating conjunction can never be a verb, so
# [subordinator, "the", pointer] is never the direct object of the
# clause before it — the pointer is the subject of its own clause
# and reads its verb ("The former said that the latter wins." stays
# side B; "The former wins before the latter starts." stays
# shared-"both", the two-clause reading). The same "a word that
# cannot be a verb can never be the verb slot" idea as the Run 57
# guards, extended to the clause-heads the probe measured
# (/tmp/probe_run58b_that.py, /tmp/probe_run58c_subordinators.py).
# A bare prepositional use reads the same either way — "The former
# wins before the latter." has no verb after the pointer, so the
# pointer reads nothing with or without the exclusion — the
# exclusion only ever matters when a verb follows the pointer,
# which is exactly the clause case. "than" is not repeated here:
# it is already a preceder.
_POINTER_SUBORDINATORS = frozenset({
    "that", "whether", "if", "when", "while", "before", "after",
    "because", "although", "though", "unless", "until", "since",
    "as", "whereas", "once",
})

# Verbs that take a finite ("that"-)clause as their complement (Run
# 58): "knows the latter wins", "said the latter wins", "claims the
# latter is faster". After one of these, [verb, "the", pointer] is a
# complement clause, not a direct object — the pointer is the subject
# of its own clause ("Everyone knows the latter wins." stays side B),
# so the direct-object rule must not fire on them. Base forms and
# irregular pasts both, the way ``_POINTER_VERBS`` lists them
# (``_word_stems`` derives no irregular: "said" never stems to
# "say"). The set is deliberately verbs of saying / knowing /
# believing / showing — the class that takes a "that"-clause. A verb
# that takes both ("tells the latter" = informs it, or "tells [me]
# that the latter wins") fails closed to the old behaviour (shared),
# which is the safe direction. "beats"/"trounces" take no clause,
# so the headline rule is untouched by this set.
_POINTER_COMPLEMENT_VERBS = frozenset({
    # saying
    "say", "said", "tell", "told", "claim", "report", "note",
    "mention", "suggest", "recommend", "explain", "describe",
    "admit", "agree", "argue", "announce", "state", "promise",
    "warn", "insist", "deny",
    # knowing / believing
    "know", "knew", "think", "thought", "believe", "expect",
    "hope", "feel", "felt", "find", "found", "assume", "suppose",
    "realize", "recognize", "understand", "understood",
    "remember", "forget", "decide", "doubt", "guess", "learn",
    # perceiving / showing
    "hear", "heard", "see", "saw", "show", "showed", "prove",
    "mean", "meant", "imply", "indicate",
})

# Sentence discourse adverbials (Run 59): words that head a clause as
# a discourse adverbial and can never be a verb — "Instead the former
# wins.", "Therefore the latter wins.", "Clearly the former wins." The
# Run 58 comma signal rescued these only with the comma ("Instead, the
# former wins."); without it the direct-object backward rule read the
# adverbial as the verb before "the <pointer>" and the fact stayed
# shared, pinned as the residual. The word is the signal now, not the
# punctuation — the same "a word that cannot be a verb can never be
# the verb slot" idea as the Run 57/58 guards. A discourse adverbial
# never sits between a verb and its direct object in real English, so
# the exclusion cannot steal a genuine object ("The former beats the
# latter wins the prize." still reads "beats" — probe-measured,
# /tmp/probe_run59_discourse.py). The 17 Run 58 lead-ins plus the
# conjunctive / stance / time adverbials the probe measured; every
# word verified programmatically to be in no gate set as a verb or a
# noun, and no stem of one overlaps ``_POINTER_VERBS`` /
# ``_POINTER_NOUNS``. "however" is already a leader and is repeated
# here so the set names the whole family in one place.
_POINTER_DISCOURSE_ADVERBIALS = frozenset({
    # the 17 Run 58 lead-ins
    "instead", "meanwhile", "however", "thus", "hence", "perhaps",
    "maybe", "surely", "certainly", "indeed", "anyway", "finally",
    "clearly", "obviously", "frankly", "actually", "unfortunately",
    # conjunctive
    "therefore", "moreover", "furthermore", "nevertheless",
    "nonetheless", "consequently", "accordingly", "overall",
    # stance / time
    "ultimately", "initially", "eventually", "similarly", "likewise",
    "conversely", "notably", "importantly", "interestingly",
    "surprisingly", "fortunately", "sadly", "basically", "essentially",
    "generally", "typically",
})

# Multi-word sentence discourse markers (Run 60): the phrases that
# head a clause the way the single words above do — "In fact the
# former wins.", "On the other hand the latter wins.", "For example
# the former wins." A one-word set cannot cover these, and the last
# word of the phrase reads as the verb before "the <pointer>":
# "fact" is a noun, "turn" / "end" / "run" / "return" / "last" are
# listed verbs — so the direct-object backward rule read every one
# of them as the pointer's verb and the fact stayed shared, pinned
# as the Run 59 residual. The check is a tail match on the clause's
# words (see ``_clause_ends_with_discourse_marker``), so the phrase
# must sit immediately before "the <pointer>". A discourse marker
# never sits between a verb and its direct object in real English,
# so the exclusion cannot steal a genuine object — the same argument
# as Run 59 ("The former beats the latter wins the prize." still
# reads "beats"); garbled input ("The former beats in fact the
# latter wins the prize.") reads both subjects and lands
# shared-"both", the safe direction, pinned by test. Three phrases
# are deliberately NOT in this set: "in contrast" / "by contrast"
# — their last word "contrast" is already a preceder, so the
# boolean below already returns False for them; what blocked them
# was the two-word preceder lookback above, fixed separately — and
# "at first", whose last word "first" is already a pointer word
# (probe-measured: it worked before this run). Every phrase's last
# word was verified programmatically to be in no complement-verb
# set; the listed-verb last words are the point of the fix, not a
# collision — the boolean treats any non-excluded word as a
# possible verb, which is exactly the misread being fixed.
_POINTER_DISCOURSE_MARKERS = frozenset({
    ("in", "fact"),
    ("in", "other", "words"),
    ("in", "addition"),
    ("in", "conclusion"),
    ("in", "summary"),
    ("in", "short"),
    ("in", "brief"),
    ("in", "essence"),
    ("in", "practice"),
    ("in", "theory"),
    ("in", "reality"),
    ("in", "truth"),
    ("in", "effect"),
    ("in", "turn"),
    ("in", "comparison"),
    ("by", "comparison"),
    ("in", "response"),
    ("in", "return"),
    ("in", "exchange"),
    ("in", "the", "end"),
    ("in", "the", "long", "run"),
    ("in", "the", "short", "term"),
    ("in", "the", "long", "term"),
    ("in", "general"),
    ("in", "particular"),
    ("in", "any", "case"),
    ("in", "any", "event"),
    ("in", "the", "meantime"),
    ("in", "the", "first", "place"),
    ("in", "the", "second", "place"),
    ("in", "the", "main"),
    ("in", "the", "final", "analysis"),
    ("in", "the", "first", "instance"),
    ("on", "the", "other", "hand"),
    ("on", "the", "contrary"),
    ("on", "balance"),
    ("on", "average"),
    ("on", "the", "whole"),
    ("on", "reflection"),
    ("at", "the", "same", "time"),
    ("at", "last"),
    ("at", "least"),
    ("at", "most"),
    ("at", "best"),
    ("at", "worst"),
    ("by", "the", "way"),
    ("by", "the", "same", "token"),
    ("for", "example"),
    ("for", "instance"),
    ("for", "starters"),
    ("for", "one", "thing"),
    ("as", "a", "result"),
    ("as", "a", "matter", "of", "fact"),
    ("as", "it", "happens"),
    ("as", "it", "turns", "out"),
    ("as", "a", "rule"),
    ("to", "be", "fair"),
    ("to", "be", "honest"),
    ("to", "be", "sure"),
    ("to", "be", "frank"),
    ("all", "in", "all"),
    ("after", "all"),
    ("above", "all"),
})

# Words that can follow a fronted-accompaniment verb as a single bare
# word but are NOT its object (Run 55): time/place adverbials ("comes
# home", "comes today", "goes well" — "well" is a leader, covered by
# the leader check below, not listed here), direction particles
# ("comes back", "comes out"), prepositions ("comes under fire" —
# "under" is the preposition, not the object), negation ("comes not")
# and pronouns ("comes this"). A bare noun object ("comes victory")
# is none of these, so the follower check reads it as the object —
# but without this set "behind" would read as one too, and the Run 52
# repair ("It is cheap, and with the latter close behind.") would
# break: "close" is a listed verb and "behind" would be its bare
# object. Words already excluded by the other gate sets (leaders,
# ``_POINTER_ADVERBS``, ``_LY_NON_ADVERBS``, pointer words,
# prepositions in ``_POINTER_PREPOSITIONS``) are not repeated here.
_FRONTED_ACCOMPANIMENT_NON_NOUNS = frozenset({
    # time adverbials
    "today", "tomorrow", "yesterday", "tonight", "soon", "late",
    "last", "next",
    # place / direction adverbials and particles
    "home", "here", "there", "back", "ahead", "along", "forward",
    "away", "around", "out", "in", "on", "up", "down", "over",
    "forth", "off", "together", "alongside",
    # manner adjectives that complete the verb ("comes true",
    # "comes clean", "comes short", "comes alive")
    "true", "alive", "apart", "loose", "clean", "short", "fast",
    "slow", "hard", "easy",
    # prepositions (not in ``_POINTER_PREPOSITIONS``)
    "by", "for", "of", "at", "as", "like", "under", "into", "onto",
    "upon", "through", "across", "between", "among", "without",
    "within", "before", "after", "during", "since", "until",
    "toward", "towards", "via", "per", "behind", "beyond", "above",
    "below", "beneath", "beside", "besides",
    # negation
    "not", "no", "never",
    # pronouns / demonstratives
    "it", "he", "she", "they", "we", "you", "i", "this", "that",
    "these", "those", "who", "what", "which",
})

# Role nouns (Run 68): people/roles, collectives, and step-like
# process nouns whose REGULAR PLURAL slips through the
# ``first_verb_shaped`` gate in ``_is_fronted_accompaniment`` — the
# stem strip cannot tell "employees" the noun from "outshines" the
# verb, so both carried an inflection and both passed. The gate
# already knew the whole-thing nouns in ``_POINTER_NOUNS``
# ("models" stays shared through ``_is_fronted_accompaniment_verb``),
# and the singulars never reached it (nothing to strip), so this
# set only has to name the nouns the gate does not already know.
# Base forms only — ``_is_plural_role_noun`` strips the plural the
# same way ``_word_stems`` does, so "employees" -> "employee" and
# "bosses" -> "boss". Deliberately disjoint from ``_POINTER_VERBS``
# (verified programmatically): a listed verb always wins the gate,
# so "builds"/"releases" still land — the verb reading of a listed
# verb is real, the noun reading of a role noun is the one that
# fails closed. Words already in ``_POINTER_NOUNS`` ("editor",
# "client") are not repeated here — they never reach the gate.
_FRONTED_ROLE_NOUNS = frozenset({
    # people / roles
    "employee", "worker", "manager", "developer", "engineer",
    "user", "customer", "student", "teacher", "member", "leader",
    "analyst", "designer", "researcher", "operator",
    "administrator", "owner", "author", "reviewer", "tester",
    "supporter", "follower", "subscriber", "player",
    "participant", "colleague", "partner", "vendor", "contractor",
    "intern", "executive", "director", "founder", "supervisor",
    "chief", "officer", "consultant", "specialist", "expert",
    "teammate", "ceo", "boss", "staff",
    # collectives
    "team", "group", "crew",
    # step-like process nouns
    "step", "stage", "phase", "task", "item", "part", "piece",
    "component", "element", "function", "module", "unit", "level",
    "point", "aspect", "factor", "detail", "result", "outcome",
    "attempt", "effort", "action", "event", "case", "example",
    "instance",
})


def _is_plural_role_noun(word: str) -> bool:
    """True when ``word`` is the regular plural of a role noun
    (Run 68): strip the plural suffix the same way ``_word_stems``
    does ("employees" -> "employee", "bosses" -> "boss",
    "colleagues" -> "colleague") and check the base against
    ``_FRONTED_ROLE_NOUNS``. Only the plural is checked on
    purpose: the "-ed"/"-ing" forms of the same roots are verb
    forms with no noun reading ("stepped" is never a noun), so
    they keep passing the gate as verbs — the hole was the
    plural, and only the plural is closed. Irregular plurals
    ("people", "men") never stripped anything, so they already
    failed the gate before this run."""
    if len(word) > 3 and word.endswith("ies"):
        return word[:-3] + "y" in _FRONTED_ROLE_NOUNS
    if len(word) > 2 and word.endswith(
        ("ches", "shes", "sses", "xes", "zes", "oes")
    ):
        return word[:-2] in _FRONTED_ROLE_NOUNS
    if len(word) > 1 and word.endswith("s") and not word.endswith("ss"):
        return word[:-1] in _FRONTED_ROLE_NOUNS
    return False

# Time adverbials that may sit between a comparative pointer and its
# verb (Run 66): "The latter yesterday wins the prize.", "And with
# the latter last week wins the prize." Both forms stayed shared —
# the time word is no verb the gate reads ("yesterday" fails the
# verb slot outright; "last week" only ever worked by accident,
# "last" being a listed verb). The two-word phrases are headed by
# ``_FRONTED_TIME_HEADS`` and completed by a time noun; the
# single-word set is the time section of
# ``_FRONTED_ACCOMPANIMENT_NON_NOUNS`` above plus "now"/"then",
# which are leaders, not denylist words — between a pointer and its
# verb they can only be time adverbials (a verb phrase cannot end
# in a conjunction or discourse adverb, the Run 53 argument), so
# they are skipped here the same way. A stacked phrase ("last
# Monday morning") takes a second time noun. None of the time nouns
# is a verb or noun the gate reads (probe-verified,
# /tmp/probe_run66_time_adverbial.py) except "fall" ("falls" is a
# listed verb) — the skip consumes the phrase before any verb
# check, so the stem never matters here. Hour-scale units ("hour",
# "minute", "second") are deliberately NOT here: "second" collides
# with a pointer word, and the rest are near-never time adverbials
# in a comparison fact.
_FRONTED_TIME_HEADS = frozenset({"last", "next", "this"})
_FRONTED_TIME_NOUNS = frozenset({
    "week", "month", "year", "morning", "evening", "afternoon",
    "night", "weekend", "time", "day",
    "monday", "tuesday", "wednesday", "thursday", "friday",
    "saturday", "sunday",
    "spring", "summer", "autumn", "fall", "winter",
})
_FRONTED_TIME_ADVERBIALS = frozenset({
    "yesterday", "today", "tomorrow", "tonight", "soon", "late",
    "now", "then",
})

# Words that make up a comparative pointer phrase themselves — used to
# skip a parenthetical contrast ("The latter, unlike the former, is
# faster."): the pointer's real follower is the verb after the
# parenthetical closes.
_POINTER_WORDS = frozenset({"former", "latter", "first", "second"})

# Adverbs that may sit between a comparative pointer and its follower
# ("The latter clearly outshines the other.", "The former really is
# faster." — Run 42). Curated, not a "-ly" suffix rule: a suffix rule
# would swallow nouns like "family" ("The former family business ..." —
# "family" is not an adverb, and skipping it would invent a pointer).
# None of these is in ``_POINTER_VERBS`` or ``_POINTER_NOUNS``, so the
# skip can never steal a word the verb/noun checks would have read.
# At most two in a row are skipped ("very clearly") — a third adverb
# fails closed, like any unknown follower: a wrong attribution is worse
# than a shared bucket (Run 36). The skip is safe against the Run 39
# leak controls because those all put a noun in the follower slot
# ("step", "CEO", "employee") — a noun is never skipped, so the adverb
# never gets a chance to look past it. Run 43 adds a guarded "-ly"
# fallback for adverbs this list does not know (see
# ``_is_unknown_pointer_adverb``): the suffix alone is not enough —
# the word must not be a known "-ly" noun/name/adjective
# (``_LY_NON_ADVERBS``) and must not be a known verb or noun.
# Run 44 adds the non-"-ly" adverbs the list did not know (see below):
# the "-ly" fallback never fired on them, so "The latter outright
# outshines the other." failed closed at level 2.
_POINTER_ADVERBS = frozenset({
    # degree / intensifiers
    "clearly", "obviously", "really", "simply", "definitely",
    "certainly", "surely", "truly", "indeed", "actually", "basically",
    "essentially", "literally", "merely", "barely", "hardly",
    "scarcely", "nearly", "almost", "quite", "very", "far", "much",
    "even", "just", "still",
    # frequency
    "often", "usually", "always", "never", "rarely", "seldom",
    "sometimes", "frequently", "typically", "generally", "normally",
    "regularly", "occasionally", "routinely", "consistently",
    # manner / stance
    "notably", "significantly", "slightly", "greatly",
    "substantially", "considerably", "remarkably", "surprisingly",
    "dramatically", "easily", "quickly", "rapidly", "slowly",
    "carefully", "directly", "instantly", "immediately",
    "automatically", "natively", "seamlessly", "effortlessly",
    "ultimately", "eventually", "finally", "initially", "originally",
    "previously", "recently", "currently", "somehow", "somewhat",
    "partly", "largely", "mostly", "mainly", "primarily",
    "increasingly", "also", "too",
    # non-"-ly" adverbs the list did not know (Run 44): degree
    # ("rather", "pretty"), time / frequency ("ever", "yet",
    # "already", "once", "twice", "again"), replacement ("instead"),
    # comparative ("better", "best"), modal ("maybe", "perhaps",
    # "sure", "doubtless") and conjunctive ("thus", "hence",
    # "however", "meanwhile") — plus the "-right" intensifiers
    # ("outright", "downright"). Verified disjoint from the
    # verb/noun/preceder/pointer-word lists, words and stems
    # (probe, /tmp/probe_run44_adverbs.py), so the skip still never
    # steals a word the verb/noun checks would have read. "rather",
    # "instead", "better" and "best" are also comparative markers —
    # the marker gate reads the raw text, so the skip does not
    # interfere with it. Deliberately NOT here: "well" (a noun —
    # "The latter well runs dry."), "so" ("so-called" would read
    # "called" as the verb — "The former so-called CEO praised the
    # tool."), "fast"/"hard"/"clean"/"straight"/"direct" (adjectives
    # before a listed noun — "The former fast service wins."),
    # "back" ("The former back end runs faster."), "way" (a noun),
    # "forthright"/"upright"/"real" (adjectives, near-never adverbs
    # in this slot), "worse"/"more" (unnatural before a verb; "more"
    # is a marker, not an adverb here). All pinned shared by test.
    "outright", "downright", "rather", "pretty", "ever", "yet",
    "already", "once", "twice", "again", "instead", "better", "best",
    "maybe", "perhaps", "sure", "thus", "hence", "however",
    "meanwhile", "doubtless",
})
_MAX_POINTER_ADVERBS = 2

# "-ly" words that are NOT adverbs and must never be skipped as one
# (Run 43): nouns and adjectives that can head a noun phrase after a
# pointer — "The former family business ..." (Run 42's counterexample
# against a bare "-ly" suffix rule), "The former daily routine ...",
# "The former friendly team ..." — plus common given names ending in
# "-ly" ("The latter Kelly ..."). A word here is read as the pointer's
# follower, never skipped past. The set is the guard that lets the
# "-ly" fallback in ``_is_unknown_pointer_adverb`` exist at all: a
# "-ly" noun skipped past would invent a pointer the way "family"
# would have, and a name skipped past would read its verb as the
# pointer's. Words that are adverbs in the verb slot ("only",
# "likely") are deliberately NOT here.
_LY_NON_ADVERBS = frozenset({
    # nouns
    "family", "ally", "folly", "belly", "jelly", "rally", "valley",
    "gully", "bully", "holly", "dally", "sally", "molly", "polly",
    "woolly", "jolly", "silly", "chilly", "hilly",
    # adjectives (never adverbs): time words and manner adjectives
    "daily", "weekly", "monthly", "yearly", "early", "ugly", "lovely",
    "lonely", "lively", "lowly", "homely", "comely", "costly",
    "deadly", "godly", "manly", "elderly", "friendly",
    # given names
    "billy", "willy", "shelly", "kelly", "lilly", "emily",
    # Run 46: more given names ending directly in "-ly" ("Kimberly",
    # "Beverly", "Lily" ...). Only the direct "-ly" spelling breaks:
    # names ending in "-ley" ("Kimberley", "Ashley", "Wesley",
    # "Stanley") never reach the fallback — "ley" does not end in
    # "ly" — so they were never broken and need no entry. Each name
    # here is verified disjoint from the verb/noun/adverb lists
    # (probe, /tmp/probe_run46_inplace.py), so adding one can never
    # steal a word the verb/noun checks would have read.
    "kimberly", "beverly", "lily", "carly", "dolly", "nelly",
    "tilly", "milly", "wally", "gilly", "jilly", "everly",
})

# Words that show a fact is comparing the two sides rather than listing
# steps: the canonical "than" construction, more/less and the comparative
# adjectives, and the comparison/contrast vocabulary. Deliberately NOT
# here: "while"/"whereas" — "The first step runs while the download
# finishes." is a sequence, not a comparison, and would slip through the
# gate on those. A marker anywhere in the fact counts — facts are single
# sentences, and the ordinal + marker together are the signal.

# Run 61: the two pieces the fronted-"with" marker is built from.
# They are built from the same sets the kind gate consults, so the
# marker and the gate cannot drift apart when a later run curates a
# word: the adverb slot is every non-"-ly" member of
# ``_POINTER_ADVERBS`` ("quite", "pretty", "just", ...) plus the
# "-ly" fallback the old pattern already had, and the bare-object
# arm excludes the articles and the denylist
# (``_FRONTED_ACCOMPANIMENT_NON_NOUNS``) the way
# ``_is_bare_accompaniment_noun`` does.
_FRONTED_WITH_ADVERB = (
    r"(?:"
    + "|".join(sorted(w for w in _POINTER_ADVERBS if not w.endswith("ly")))
    + r"|[a-z]+ly)"
)
_FRONTED_WITH_BARE_OBJECT_DENY = (
    "(?!"
    + "|".join(
        [r"the\b", r"a\b", r"an\b"]
        + [w + r"\b" for w in sorted(_FRONTED_ACCOMPANIMENT_NON_NOUNS)]
    )
    + ")"
)
# Run 63: the parenthetical contrast that may sit between the verb
# and its object ("outshines, unlike the former, the prize") — the
# same single-word preceders the kind gate skips in
# ``_is_fronted_accompaniment``, longest first so "versus" wins
# over "vs", so the marker and the gate cannot drift apart. The
# comma after the verb is already consumed by the verb slot's
# ``[,;]?``; the parenthetical carries its own closing ``[,;]?``.
# Run 64: the head may be a multi-word phrase ("in contrast to the
# former", "compared with the former", "instead of the former") and
# the contrast may name "the other" ("unlike the other") — the
# head alternation is built from the same phrase sets the kind gate
# consults (``_POINTER_CONTRAST_PHRASES_3`` /
# ``_POINTER_CONTRAST_PHRASES_2`` / ``_POINTER_PRECEDERS``), longest
# first so "in contrast to" wins over "contrast" and "compared
# with" over "compared", so the marker and the gate cannot drift
# apart again. Without it ordinals stayed shared in the multi-word
# forms while pronouns landed (the Run 61/62 gap pattern) — "in"
# is on the bare-object denylist, so the bare-object arm could not
# rescue them either.
_FRONTED_WITH_PARENTHETICAL_HEAD = (
    r"(?:"
    + "|".join(
        sorted(
            [r"\s+".join(phrase) for phrase in _POINTER_CONTRAST_PHRASES_3]
            + [r"\s+".join(phrase) for phrase in _POINTER_CONTRAST_PHRASES_2]
            + sorted(_POINTER_PRECEDERS),
            key=len,
            reverse=True,
        )
    )
    + r")"
)
_FRONTED_WITH_PARENTHETICAL = (
    r"(?:\s*"
    + _FRONTED_WITH_PARENTHETICAL_HEAD
    + r"\s+the\s+(?:former|latter|first|second|other)[,;]?)?"
)
# Run 64: the same parenthetical may sit between the pointer and its
# verb ("And with the second, in contrast to the first, comes the
# prize.") — the marker needs the slot there too, or ordinals stay
# shared in the pre-verb position while pronouns land. It sits after
# the pre-verb adverb group and before the verb slot, with a second
# adverb group after it — the same order the gate reads (adverbs,
# then the parenthetical, then adverbs again). The trailing ``\s*``
# is the slot's own: the post-verb slot's closing comma is followed
# by the second adverb group's ``\s+`` / the object's ``\s+``, but
# here the verb follows directly. The kind gate still does the
# attributing, so a marker that fires where the gate fails closed
# changes nothing.
_FRONTED_WITH_PRE_VERB_PARENTHETICAL = (
    _FRONTED_WITH_PARENTHETICAL + r"\s*"
)
# Run 66: the time adverbial that may sit between the pointer and
# its verb ("last week wins", "yesterday wins") — built from the
# same sets the kind gate consults (``_FRONTED_TIME_ADVERBIALS`` /
# ``_FRONTED_TIME_HEADS`` / ``_FRONTED_TIME_NOUNS``), so the marker
# and the gate cannot drift apart. The stacked form ("last Monday
# morning") takes a second time noun, the way the gate reads it,
# and the slot carries its own optional pause comma, the Run 62
# way. The whole slot is optional: without it the arms read exactly
# as before. It is belt and braces as much as a fix — the old
# marker already fired on these forms by accident (it read the time
# word as the verb and the real verb as its bare object, the Run 64
# pattern), so ordinals land either way; naming the shape keeps
# that accident from being load-bearing if the verb slot ever
# tightens (probe-verified, /tmp/probe_run66_time_adverbial.py).
_FRONTED_WITH_TIME_ADVERBIAL = (
    r"(?:(?:"
    + "|".join(sorted(_FRONTED_TIME_ADVERBIALS))
    + r")|(?:"
    + "|".join(sorted(_FRONTED_TIME_HEADS))
    + r")\s+(?:"
    + "|".join(sorted(_FRONTED_TIME_NOUNS))
    + r")(?:\s+(?:"
    + "|".join(sorted(_FRONTED_TIME_NOUNS))
    + r"))?[,;]?\s+)?"
)
_COMPARATIVE_MARKERS = (
    r"\bthan\b",
    r"\bmore\b",
    r"\bless\b",
    r"\bmost\b",
    r"\bleast\b",
    r"\bbetter\b",
    r"\bworse\b",
    r"\bbest\b",
    r"\bworst\b",
    r"\bfaster\b",
    r"\bslower\b",
    r"\bcheaper\b",
    r"\bhigher\b",
    r"\blower\b",
    r"\blonger\b",
    r"\bshorter\b",
    r"\bstronger\b",
    r"\bweaker\b",
    r"\beasier\b",
    r"\bharder\b",
    r"\bsafer\b",
    r"\bnewer\b",
    r"\bolder\b",
    r"\bbigger\b",
    r"\bsmaller\b",
    r"\blarger\b",
    r"\bquicker\b",
    r"\bsimpler\b",
    r"\bfastest\b",
    r"\bslowest\b",
    r"\bcheapest\b",
    r"\bhighest\b",
    r"\blowest\b",
    r"\blongest\b",
    r"\bshortest\b",
    r"\bstrongest\b",
    r"\bweakest\b",
    r"\beasiest\b",
    r"\bgreatest\b",
    r"\bcompared\b",
    r"\bcomparison\b",
    r"\bversus\b",
    r"\bvs\b",
    r"\binstead\b",
    r"\brather\b",
    r"\bunlike\b",
    # Run 52: the prepositional-object compare verbs — the marker is
    # the verb itself, so an ordinal fact whose only marker is the
    # verb ("The first contrasts with the second runs.", "The first
    # clashes with the second runs.") consults its ordinals. "differs"
    # already had one (``\\bdiffers?\\b`` above); "contrast" widens
    # from the bare word to its inflections ("contrasts" matched
    # nothing before — the ordinal "contrasts" case had no context
    # at all, probe-measured). The patterns are loose on purpose
    # (cf. ``outperform\\w*``): a marker only enables ordinal
    # consultation, the kind gate still does the attributing.
    r"\bcontrast\w*\b",
    r"\bclash\w*\b",
    r"\bcompet\w*\b",
    r"\bvar(?:y|ies|ied)\b",
    r"\bdeviat\w*\b",
    r"\bdiverg\w*\b",
    # Run 53: "belong" — the marker is the verb itself, same as the
    # Run 52 verbs: an ordinal dative whose only marker is the verb
    # ("To the second belongs the prize.", "And to the second
    # belongs the prize.") consults its ordinals. The kind gate
    # still does the attributing — a sequence fact ("The first step
    # belongs to the setup.") stays shared because "step" is no
    # pointer follower (pinned by test).
    r"\bbelong\w*\b",
    # Run 54: the fronted "with" inversion — the marker is the
    # construction, NOT the bare verb: a plain "come" marker would
    # newly attribute "The first comes home." (probe-measured: kind
    # "verb", context False today — the context gate is the only
    # thing keeping it shared), so the pattern names the fronted
    # shape itself ("with the first/second" + come/came/arrive/
    # go/went). An ordinal fact in that shape ("And with the second
    # comes the prize.") consults its ordinals; the kind gate still
    # does the attributing — a sequence fact ("The first step comes
    # with the setup.") stays shared because "step" is no pointer
    # follower (pinned by test). Run 55: "follow" / "appear" join
    # the construction — "follow" and "appear" are already listed
    # verbs, so the kind gate read them all along (probe-measured:
    # kind "verb", context False — the marker was the only missing
    # piece), and the same narrow shape keeps them from leaking:
    # "The first appears with the second prize." has no "with the
    # first/second" + verb, so it stays shared (pinned by test).
    # Run 55: up to two "-ly" adverbs (or "very") may sit between
    # the ordinal and the verb ("And with the second clearly comes
    # the prize.") — the kind gate already skipped them for pronouns,
    # the marker was the only gap for ordinals. The verb alternation
    # is still the guard: a noun in that slot ("The guide ships
    # with the first appears in the index." — a relative clause, the
    # backward rule reads the ordinal as the object) never reaches
    # the marker's verb, so it stays shared (probe-measured).
    # Run 56: a pause comma may sit at either joint of that shape
    # ("In the end, with the second, comes the prize.", "with the
    # second clearly, comes the prize.") — the kind gate reads
    # through the comma since the Run 56 close-guard rewrite, and
    # the marker now does too. The shape is still the guard: the
    # comma alone never creates context ("The first, comes home."
    # has no "with the first" + verb, so it stays shared).
    # Run 61: the shape, not the verb list. "And with the second
    # outshines the prize." stayed shared because the marker named
    # seven verbs and "outshines" is none of them — while the kind
    # gate already read it as the verb (probe: kind "verb", context
    # False). The verb slot is now any word, and the object after
    # it is what proves the slot: an article + word ("outshines the
    # prize") or a bare content word ("outshines victory"). The
    # adverb slot widens the same way — every non-"-ly" adverb the
    # kind gate skips ("quite", "pretty", "just", ...) plus the
    # "-ly" fallback the old pattern already had — so "And with the
    # second quite follows the prize." consults its ordinals the
    # way "clearly" already did. Both pieces are built from the
    # sets the kind gate consults (see ``_FRONTED_WITH_ADVERB`` /
    # ``_FRONTED_WITH_BARE_OBJECT_DENY`` above), so a later
    # curation cannot leave the marker behind the gate again. The
    # shape is still the guard: a noun in the verb slot with no
    # article after it ("CEO wins the prize"), a determiner in the
    # slot ("the former wins the prize", the dislocated subject —
    # the verb slot carries its own determiner lookahead), and a
    # relative clause ("ships with the first, appears in the
    # index" — "appears" takes no article object, "in" is on the
    # denylist) never reach the marker's object, and the kind gate
    # still does the attributing on every shape the marker does
    # match — a mid-clause "with the first" ("The box comes with
    # the first, contains the manual.") reads the ordinal as the
    # object there, marker or no marker (probe-measured).
    # Run 62: a pause comma (or semicolon) after the verb is a joint
    # of the shape too — "And with the second outshines, the prize."
    # stayed shared (the Run 61 residual) although the kind gate
    # already read it as the verb: it strips punctuation from its
    # word lists, so the comma never reached it — only the marker
    # saw the comma and refused. The verb slot now carries an
    # optional ``[,;]?`` in both arms, so a comma before the article
    # object ("outshines, the prize"), before a bare-noun object
    # ("outshines, victory"), and before a post-verb adverb
    # ("outshines, clearly the prize") all consult their ordinals
    # the way the no-comma forms already did. The kind gate still
    # does the attributing, so nothing the gate fails closed on
    # moves: a noun in the verb slot ("CEO, wins the prize"),
    # a homograph bare object ("outshines, change"), a denylist
    # word ("outshines, home") and the three-adverb cap all stay
    # shared, and a double comma ("outshines,, the prize") still
    # fails closed — one ``[,;]?`` matches one comma.
    # Run 63: a parenthetical contrast may sit between the verb and
    # its object ("And with the second outshines, unlike the former,
    # the prize." — the Run 62 residual): the kind gate already
    # reads through it, but the marker refused, so ordinals stayed
    # shared while pronouns landed. The parenthetical slot sits
    # after the post-verb adverb group, with a second adverb group
    # after it — the same order the gate reads (adverbs, then the
    # parenthetical, then adverbs again) — so "clearly, unlike the
    # former," and "unlike the former, clearly" both consult their
    # ordinals. The kind gate still does the attributing, so a
    # marker that fires where the gate fails closed changes nothing.
    r"\bwith\s+the\s+(?:first|second)[,;]?\s+(?:"
    + _FRONTED_WITH_ADVERB
    + r"[,;]?\s+){0,2}"
    + _FRONTED_WITH_PRE_VERB_PARENTHETICAL
    + r"(?:"
    + _FRONTED_WITH_ADVERB
    + r"[,;]?\s+){0,2}"
    + _FRONTED_WITH_TIME_ADVERBIAL
    + _FRONTED_WITH_PRE_VERB_PARENTHETICAL
    + r"(?:"
    + _FRONTED_WITH_ADVERB
    + r"[,;]?\s+){0,2}(?!the\b|a\b|an\b)[a-z]+[,;]?(?:\s+"
    + _FRONTED_WITH_ADVERB
    + r"[,;]?){0,2}"
    + _FRONTED_WITH_PARENTHETICAL
    + r"(?:\s+"
    + _FRONTED_WITH_ADVERB
    + r"[,;]?){0,2}\s+(?:the|a|an)\s+[a-z]+\b",
    r"\bwith\s+the\s+(?:first|second)[,;]?\s+(?:"
    + _FRONTED_WITH_ADVERB
    + r"[,;]?\s+){0,2}"
    + _FRONTED_WITH_PRE_VERB_PARENTHETICAL
    + r"(?:"
    + _FRONTED_WITH_ADVERB
    + r"[,;]?\s+){0,2}"
    + _FRONTED_WITH_TIME_ADVERBIAL
    + _FRONTED_WITH_PRE_VERB_PARENTHETICAL
    + r"(?:"
    + _FRONTED_WITH_ADVERB
    + r"[,;]?\s+){0,2}(?!the\b|a\b|an\b)[a-z]+[,;]?(?:\s+"
    + _FRONTED_WITH_ADVERB
    + r"[,;]?){0,2}"
    + _FRONTED_WITH_PARENTHETICAL
    + r"(?:\s+"
    + _FRONTED_WITH_ADVERB
    + r"[,;]?){0,2}\s+"
    + _FRONTED_WITH_BARE_OBJECT_DENY
    + r"[a-z]+\b",
    # Run 46: the substitution phrases are comparative vocabulary
    # too ("in place of" / "in lieu of" — the same family as
    # "instead" / "rather"): without them an ordinal fact whose only
    # marker is the phrase itself ("The first in place of the second
    # runs.") never consults its ordinals. Run 47: "in preference
    # to" joins them — a different family (preference, not
    # substitution) but the same three-word shape, and the same hole:
    # "The first in preference to the second runs." has no other
    # marker ("preference" does not match the "prefer" pattern).
    # Run 48: "in favour of" / "in favor of" join them too — the
    # same three-word shape in the preference family, British and
    # American spellings both, and the same hole: "The first in
    # favour of the second runs." has no other marker ("favour" /
    # "favor" matches nothing else in the list).
    # Run 49: "as opposed to" joins them too — the same three-word
    # shape, and the same hole: "The first as opposed to the second
    # runs." has no other marker ("runs" is a verb, not a marker,
    # and "opposed" matches nothing else in the list — "opposed" is
    # a preceder, not a marker). The "wins" cases already had a
    # marker ("wins" is one), so the marker entry only matters for
    # the ordinal facts whose only marker is the phrase itself.
    # A marker anywhere in the fact counts, and the kind gate still
    # protects sequence facts — "The first step runs in place of
    # the download." stays shared because "step" is no pointer
    # follower (pinned by test).
    r"\bin\s+place\s+of\b",
    r"\bin\s+lieu\s+of\b",
    r"\bin\s+preference\s+to\b",
    r"\bin\s+favour\s+of\b",
    r"\bin\s+favor\s+of\b",
    r"\bas\s+opposed\s+to\b",
    r"\bdifference\b",
    r"\bdiffers?\b",
    r"\badvantage\b",
    r"\boutperform\w*\b",
    r"\bbeat\w*\b",
    r"\bwins?\b",
    r"\bwinning\b",
    r"\bwon\b",
    r"\bwinner\b",
    r"\bprefer(?:s|red|ring)?\b",
)


def _has_comparative_context(text: str) -> bool:
    """True when a (lowercased) fact is making a comparison — the gate
    that keeps ordinal pronouns ("the first"/"the second") from firing
    on plain sequence language like "The first step is to install it."
    (Run 38)."""
    return any(re.search(pattern, text) for pattern in _COMPARATIVE_MARKERS)


def _word_stems(word: str) -> set:
    """Candidate base forms of a word: the word itself plus its
    un-inflected forms ("writes" -> "write", "tries" -> "try",
    "services" -> "service", "outperformed" -> "outperform",
    "released" -> "release", "models" -> "model"). Several candidates
    are kept because English spelling is ambiguous ("services" could
    stem to "servy" or "service") — the caller checks membership in a
    word set, so only a real base form ever matches."""
    stems = {word}
    if len(word) > 3 and word.endswith("ies"):
        stems.add(word[:-3] + "y")
        stems.add(word[:-1])
    elif len(word) > 2 and word.endswith(("ches", "shes", "sses", "xes", "zes", "oes")):
        stems.add(word[:-2])
    elif len(word) > 1 and word.endswith("s") and not word.endswith("ss"):
        stems.add(word[:-1])
    if len(word) > 3 and word.endswith("ed"):
        stems.add(word[:-2])
        stems.add(word[:-1])
        base = word[:-2]
        if len(base) > 1 and base[-1] == base[-2]:
            stems.add(base[:-1])
    if len(word) > 4 and word.endswith("ing"):
        stems.add(word[:-3])
        stems.add(word[:-3] + "e")
        base = word[:-3]
        if len(base) > 1 and base[-1] == base[-2]:
            stems.add(base[:-1])
    return stems


def _is_unknown_pointer_adverb(word: str) -> bool:
    """True when ``word`` looks like an adverb the curated list does
    not know (Run 43): it ends in "-ly", it is not a known "-ly"
    non-adverb (``_LY_NON_ADVERBS``), and none of its stems is a known
    pointer verb or noun — so a known verb such as "rely" is never
    skipped before the verb check reads it. English marks most adverbs
    with "-ly"; the exclusion set is what keeps the heuristic from
    swallowing a noun ("family") the way a bare suffix rule would
    (Run 42). Three letters or fewer ("fly") never count — too short
    to be a real "-ly" adverb in this slot."""
    if len(word) <= 3 or not word.endswith("ly"):
        return False
    if word in _POINTER_ADVERBS or word in _LY_NON_ADVERBS:
        return False
    stems = _word_stems(word)
    return not (stems & _POINTER_VERBS or stems & _POINTER_NOUNS)


def _skip_pointer_adverbs(words: "list[str]") -> "list[str]":
    """Drop up to ``_MAX_POINTER_ADVERBS`` leading adverbs from a word
    list (Run 42): "clearly outshines ..." reads as "outshines ...".
    A word the curated list does not know still counts when it looks
    like an adverb (Run 43 — the "-ly" fallback in
    ``_is_unknown_pointer_adverb``), so "unambiguously outshines ..."
    reads the same way. Curated and fallback skips share the cap of
    two: a third adverb still fails closed. Returns a new list; the
    input is never mutated."""
    n = 0
    while (
        n < _MAX_POINTER_ADVERBS
        and n < len(words)
        and (words[n] in _POINTER_ADVERBS or _is_unknown_pointer_adverb(words[n]))
    ):
        n += 1
    return words[n:]


# Denylist words that are also listed verbs, by stem (Run 65):
# today exactly {"last"} — the only word in both sets. Used by
# ``_is_fronted_accompaniment_verb`` so an inflected form of an
# overlapping word ("lasts", "lasted") fails closed the way its
# base form does.
_FRONTED_ACCOMPANIMENT_DENYLIST_VERBS = frozenset(
    w
    for w in _FRONTED_ACCOMPANIMENT_NON_NOUNS
    if _word_stems(w) & _POINTER_VERBS
)


def _is_fronted_accompaniment_verb(word: str) -> bool:
    """True when ``word`` can sit in the verb slot of a fronted
    accompaniment ("comes the prize", "outshines the prize" — Run 55):
    either a listed verb, or an unknown word that is none of the
    things the gate already knows — the Run 41 philosophy, one clause
    further out. The shape [leader, "with", pointer, ?, article,
    noun] is tight enough that the only realistic filler for "?" is
    a verb: a noun in the slot ("CEO", "step") is never followed by
    an article object in real English, and the article check in
    ``_is_fronted_accompaniment`` is what actually saves those —
    "And with the latter CEO wins the prize." still fails closed
    because "wins" is no article (pinned by test). Determiners are
    excluded outright, so a dislocated subject ("And with the latter,
    the former wins the prize.") can never read as a verb."""
    stems = _word_stems(word)
    # Run 65: the denylist is checked BEFORE the verb list — the set
    # is curated as words that are not verbs in this slot, and one
    # of them is also a listed verb: "last" ("lasts longer"). The
    # denylist ∩ verb-stems is exactly {"last"} (verified
    # programmatically), so this reorder changes exactly one
    # verdict — "And with the latter last the prize." now fails
    # closed ("preceded") instead of landing on B, the way the
    # other 85 denylist words already did. "last" as a verb is
    # intransitive here ("lasts longer", "lasted the winter") and
    # never takes an article object, so the verb reading of
    # "last the prize" was never a real clause. The ordinary
    # pointer-verb path is untouched — "The latter lasts longer."
    # still reads "verb" there, because that check never consults
    # this function. The denylist check is stem-aware for the
    # overlap only: "lasts"/"lasted"/"lasting" stem to "last", so
    # the exact-word check would miss them while the verb check
    # reads them — the overlap set below is computed, not
    # hardcoded, so a later curation adding another word to both
    # sets gets the same treatment. Other denylist words ("clean",
    # "loose") are not listed verbs, so their inflections ("cleans
    # the prize") still read as verbs through the shape.
    if (
        word in _FRONTED_ACCOMPANIMENT_NON_NOUNS
        or stems & _FRONTED_ACCOMPANIMENT_DENYLIST_VERBS
    ):
        return False
    if stems & _POINTER_VERBS:
        return True
    if stems & _POINTER_NOUNS:
        return False
    if word in _POINTER_ADVERBS or _is_unknown_pointer_adverb(word):
        return False
    if word in _POINTER_PRECEDERS:
        return False
    if word in _POINTER_WORDS:
        return False
    if word in ("other", "others"):
        return False
    if word in _POINTER_PREPOSITIONS:
        return False
    # The marginal verb readings in the set ("clean", "last", "loose")
    # are not comparison verbs, and the shapes they would need are
    # not comparison facts — the denylist check above already
    # returned False for them (Run 64, which added the check so a
    # bare "instead of the former" parenthetical could not misread
    # "of" as the verb and "the former" as its object).
    if word in ("the", "a", "an"):
        return False
    if word in _LY_NON_ADVERBS:
        return False
    if word in _FRONTED_DATIVE_LEADERS:
        return False
    return True


def _is_bare_accompaniment_noun(word: str) -> bool:
    """True when ``word`` can be a bare-noun object of a fronted
    accompaniment ("comes victory", "arrives success" — Run 55): an
    ordinary content noun, and none of the things the gate already
    knows or the denylist names. A verb ("comes running"), a
    side-naming noun ("comes model"), an adverb ("comes home" —
    "home" is in ``_FRONTED_ACCOMPANIMENT_NON_NOUNS``), a pointer
    word ("comes first") or a preposition ("comes under ...") is
    never a bare object, so those fail closed the way the article
    check already did for them."""
    stems = _word_stems(word)
    if stems & _POINTER_VERBS:
        return False
    if stems & _POINTER_NOUNS:
        return False
    if word in _POINTER_ADVERBS or _is_unknown_pointer_adverb(word):
        return False
    if word in _POINTER_PRECEDERS:
        return False
    if word in _POINTER_WORDS:
        return False
    if word in ("other", "others"):
        return False
    if word in _POINTER_PREPOSITIONS:
        return False
    if word in ("the", "a", "an"):
        return False
    if word in _LY_NON_ADVERBS:
        return False
    if word in _FRONTED_DATIVE_LEADERS:
        return False
    if word in _FRONTED_ACCOMPANIMENT_NON_NOUNS:
        return False
    return True


def _skip_parenthetical_contrast(words: "list[str]") -> "list[str]":
    """Skip one parenthetical contrast at the head of ``words`` (Run 64):
    [single-word preceder | two/three-word contrast phrase] + "the" +
    pointer/"other" — "unlike the former", "in contrast to the former",
    "as opposed to the former", "compared with the former", "instead
    of the former", "unlike the other". Adverbs are re-skipped after
    it (Run 42 discipline), so "..., clearly comes ..." reads through.
    At most ONE phrase is skipped — a doubled parenthetical ("unlike
    the former, unlike the latter, ...") fails closed past it, the
    Run 63 pin. The contrast names the other side either way, so "the
    other" counts as the pointer here, the same as in the Run 57
    parenthetical skip — the phrase is only ever ignored, never
    attributed on. The three-word phrases are the same ones the
    preceder check and the forward skip name (Runs 46-52), read from
    ``_POINTER_CONTRAST_PHRASES_3`` / ``_POINTER_CONTRAST_PHRASES_2``
    so the three sites cannot drift apart. Returns the input list
    itself when nothing matches (so callers can tell by identity
    whether a phrase was skipped) and a new list otherwise; the
    input is never mutated."""
    # Each arm requires a word after the phrase: a bare "[phrase] the
    # [pointer]" with nothing after it is never skipped — the Run 41
    # shape rule still needs to read it ("The former compared the
    # latter." reads "verb" on "compared" + "the latter", and a skip
    # here would empty the follower and lose the subject).
    if (
        len(words) >= 4
        and words[0] in _POINTER_PRECEDERS
        and words[1] == "the"
        and (words[2] in _POINTER_WORDS or words[2] in ("other", "others"))
    ):
        return _skip_pointer_adverbs(words[3:])
    if (
        len(words) >= 5
        and words[0:2] in _POINTER_CONTRAST_PHRASES_2
        and words[2] == "the"
        and (words[3] in _POINTER_WORDS or words[3] in ("other", "others"))
    ):
        return _skip_pointer_adverbs(words[4:])
    if (
        len(words) >= 6
        and words[0:3] in _POINTER_CONTRAST_PHRASES_3
        and words[3] == "the"
        and (words[4] in _POINTER_WORDS or words[4] in ("other", "others"))
    ):
        return _skip_pointer_adverbs(words[5:])
    return words


def _skip_time_adverbial(words: "list[str]") -> "list[str]":
    """Drop one leading time adverbial from a word list (Run 66):
    a single word ("yesterday wins", "now wins") or a two-word
    phrase headed by "last"/"next"/"this" and completed by a time
    noun ("last week wins", "next Friday wins", "this morning
    wins"). A stacked phrase takes a second time noun ("last
    Monday morning wins"). At most ONE phrase is skipped — the
    caller re-skips adverbs (and, in the fronted helper, a
    parenthetical) after it, the Run 64 discipline. Each arm
    requires a word after the phrase: a bare "[phrase]" with
    nothing after it is never skipped, the same rule as
    ``_skip_parenthetical_contrast`` — the verb check after the
    skip is what proves the slot. Returns the input list itself
    when nothing matches (so callers can tell by identity whether
    a phrase was skipped) and a new list otherwise; the input is
    never mutated."""
    if len(words) >= 2 and words[0] in _FRONTED_TIME_ADVERBIALS:
        return words[1:]
    if (
        len(words) >= 3
        and words[0] in _FRONTED_TIME_HEADS
        and words[1] in _FRONTED_TIME_NOUNS
    ):
        rest = words[2:]
        if len(rest) >= 2 and rest[0] in _FRONTED_TIME_NOUNS:
            return rest[1:]
        return rest
    return words


def _is_fronted_accompaniment(words_after: "list[str]") -> bool:
    """True when the words after a pointer (adverbs already skipped,
    a parenthetical contrast already skipped — Run 54) read as a
    fronted accompaniment: a verb followed, after up to two more
    adverbs, by an article and its object ("comes the prize",
    "arrives the package", "comes a prize") or by a bare-noun object
    ("comes victory", "arrives success" — Run 55). A time adverbial
    may sit between the pointer and its verb ("last week wins the
    prize", "yesterday wins the prize" — Run 66): it is skipped
    before the verb slot is read, with adverbs and one parenthetical
    contrast re-tried after it. A parenthetical contrast may sit
    between the verb and its object too
    ("outshines, unlike the former, the prize" — Run 63), with
    adverbs on either side of it. A second inverted clause may
    follow the first verb instead of its object ("And with the
    second outshines, in contrast to the first, comes the prize."
    — Run 67): the prize comes with the pointer, the same
    accompaniment read one clause further out — the second verb +
    its object is a second clause about the same pointer, its
    subject elided. The first verb needs its own proof there —
    it has no object after it — so the read only runs when it is
    verb-shaped (a listed verb, or an unknown word carrying a
    verb inflection): a bare noun in the first slot ("CEO",
    "model", "step") still fails closed. That shape is a whole
    clause about the pointer ("With the latter comes the prize."
    — the prize comes with the latter), so the pointer is its subject.
    The verb may be one the list does not know ("outshines the prize"
    — Run 55, the Run 41 shape argument: the word is none of the
    things the gate knows, and the article object after it is what
    proves the verb slot). Anything else fails closed: a verb with no
    object at all ("close behind" — the Run 52 parenthetical, "wins."
    at the end of a fact), a bare word that is no noun ("comes home",
    "comes today", "comes back" — the denylist), or a noun in the verb
    slot with no article after it ("CEO wins the prize" — the article
    check saves it). Only consulted by the backward preposition rule,
    where the "with" phrase starts a new clause (a leader word before
    "with", or punctuation ending the previous clause — Run 55) —
    never for a mid-clause object ("contrasts with the latter wins
    the prize." keeps the latter as the object, Run 52)."""
    # Run 66: a time adverbial may sit between the pointer and its
    # verb ("last week wins the prize", "yesterday wins the prize")
    # — it is skipped before the verb slot is read, the way the
    # parenthetical contrast is skipped after the verb. Adverbs are
    # re-skipped after it ("last week clearly wins"), and a
    # parenthetical contrast is tried once more after it too ("last
    # week, unlike the former, wins") — the Run 64 discipline, tried
    # before the adverbs and once more after. The re-try only runs
    # when a time phrase was actually skipped (identity check), so
    # a head that is a parenthetical still fails closed here — the
    # caller already skipped it. A doubled parenthetical still
    # fails closed past the one re-try.
    head = _skip_time_adverbial(words_after)
    if head is not words_after:
        head = _skip_parenthetical_contrast(head)
        head = _skip_pointer_adverbs(head)
    if not head or not _is_fronted_accompaniment_verb(head[0]):
        return False
    # Run 67: whether the first verb is verb-shaped — a listed verb,
    # or an unknown word carrying a verb inflection (``_word_stems``
    # strips one: "outshines" -> "outshine"). Only consulted by the
    # second-clause read below: there the first verb has no object
    # after it to prove the slot the way the article check does in
    # the single-clause form, so a bare noun in the slot ("CEO",
    # "model", "step" — nothing to strip) must fail closed there,
    # the way the Run 55/62 pins require. Run 68: a plural role-noun
    # ("employees", "steps") ALSO stripped one — its stem is no noun
    # the gate knew — so it passed the same check and landed. The
    # inflection arm now excludes regular plurals of role nouns
    # (``_is_plural_role_noun``): only the plural is closed, because
    # the "-ed"/"-ing" forms of the same roots are verb forms with
    # no noun reading ("stepped" is never a noun) and keep passing
    # as verbs. A listed verb still wins the gate first, so
    # "builds"/"releases" — verbs the list knows — still land.
    stems = _word_stems(head[0])
    first_verb_shaped = (
        stems & _POINTER_VERBS
        or (len(stems) > 1 and not _is_plural_role_noun(head[0]))
    )
    # Run 64: the parenthetical is tried BEFORE the adverbs are
    # skipped — "instead" is an adverb in its own right, so the
    # adverb skip would eat the head of "instead of the <pointer>"
    # before the phrase is ever seen ("And with the second
    # outshines, instead of the former, the prize." stayed shared
    # on the kind, not the marker — "instead" is a marker itself,
    # so context was never the gap). When no phrase is at the head,
    # the adverbs are skipped and the phrase is tried once more —
    # still at most one parenthetical in total, so a doubled
    # parenthetical ("unlike the former, unlike the latter, ...")
    # still fails closed past it, the Run 63 pin. Adverbs may sit
    # on either side of the phrase, so they are re-skipped after it
    # by the helper itself; a parenthetical with no object after it
    # ("outshines, unlike the former.") still fails closed below,
    # the same as a bare verb.
    rest = head[1:]
    skipped = _skip_parenthetical_contrast(rest)
    if skipped is rest:
        skipped = _skip_parenthetical_contrast(_skip_pointer_adverbs(rest))
    rest = skipped
    if not rest:
        return False
    if rest[0] in ("the", "a", "an"):
        return len(rest) >= 2
    if _is_bare_accompaniment_noun(rest[0]):
        return True
    # Run 67: a second inverted clause after the first verb ("And
    # with the second outshines, in contrast to the first, comes
    # the prize."): the prize comes with the pointer, the same
    # accompaniment read one clause further out — the first verb
    # already proved the pointer's clause, and the second verb +
    # its object is a second clause about the same pointer, its
    # subject elided. The second verb's slot is proven the same
    # way as the first (the Run 41/55 shape: a listed verb, or an
    # unknown word that is none of the things the gate knows — the
    # denylist is consulted the same way, so "last the prize" and
    # a noun in the slot, "model wins the prize", still fail
    # closed), and its object the same way (an article + word, or
    # a bare noun — "comes victory" reads the way "outshines
    # victory" does). The first verb needs its own proof here —
    # it has no object after it — so the read only runs when it
    # is verb-shaped (``first_verb_shaped`` above): a noun in the
    # first slot ("CEO wins the prize", "CEO, wins the prize",
    # "CEO, in contrast to the former, wins the prize") still
    # fails closed, the Run 55/62/63/64 pins. Adverbs may sit
    # between the second verb and its object ("comes clearly the
    # prize"), the Run 63 discipline; adverbs before the second
    # verb were already skipped with the parenthetical above
    # ("clearly comes the prize"). A bare second verb ("comes.")
    # still fails closed, the same as a bare first verb — each arm
    # requires a word after the verb, the Run 64 discipline. The
    # bare-noun check above runs first on purpose: an unknown
    # second verb ("trounces the prize") already landed before
    # this run by reading as the first verb's bare object, so only
    # the listed-verb gap is new here — the two paths agree on the
    # verdict. A parenthetical after the second verb ("comes,
    # unlike the former, the prize") is a further position and
    # still fails closed, pinned by test.
    if not first_verb_shaped:
        return False
    if not _is_fronted_accompaniment_verb(rest[0]):
        return False
    tail = _skip_pointer_adverbs(rest[1:])
    if not tail:
        return False
    if tail[0] in ("the", "a", "an"):
        return len(tail) >= 2
    return _is_bare_accompaniment_noun(tail[0])


def _has_verbless_pointer_subject(text_before: str) -> bool:
    """True when the clause before a fronted "with" phrase already
    has a comparative pointer as its subject that is still waiting
    for its verb (Run 56): "The former, with the latter, wins the
    prize." — the former has no verb yet, so the verb after the
    comma ("wins") is the former's, not the latter's, and the
    "with" phrase is a parenthetical, not a new clause. A pointer
    that already has its verb ("The former wins, with the latter,
    comes the prize.") is a finished clause, so the verb after the
    comma belongs to the pointer after "with" and the phrase IS a
    new clause. Only the clause's FIRST pointer is read — a later
    one is usually the object ("The former beats the latter, ..."),
    not a subject waiting for a verb. The text is cut at the last
    sentence boundary, so a pointer in an earlier sentence ("The
    former is slow. In the end, with the latter, comes the prize.")
    never blocks a later fronted phrase. An unknown verb between
    the pointer and "with" ("trounces") is not in ``_POINTER_VERBS``,
    so the guard stays on — failing closed, the safe direction."""
    segment = re.split(r"[.!?;]", text_before)[-1]
    words = re.findall(r"[a-z0-9]+", segment)
    for i, word in enumerate(words):
        if word not in _POINTER_WORDS:
            continue
        between = words[i + 1:]
        if between and between[-1] == "with":
            between = between[:-1]
        return not any(_word_stems(w) & _POINTER_VERBS for w in between)
    return False


def _clause_ends_with_discourse_marker(words: "list[str]") -> bool:
    """True when a clause's words end in a multi-word discourse
    marker (Run 60): the phrase sits immediately before "the
    <pointer>", so the pointer heads its own clause and is not the
    direct object of the clause before it. The match is an exact
    tail match, so a marker phrase in the middle of the clause
    never fires — "The former, in the end, gave the prize to the
    latter." still reads the latter as the object, because "in the
    end" is not at the tail. No phrase in the set is a suffix of
    another, so the longest match never hides a shorter one."""
    return any(
        len(words) >= len(marker) and words[-len(marker):] == list(marker)
        for marker in _POINTER_DISCOURSE_MARKERS
    )


def _pointer_use_kind(text: str, match: "re.Match[str]") -> str:
    """How a comparative pointer ("the former"/"the latter"/"the first"/
    "the second") is used in a (lowercased) fact: "verb" (followed by a
    verb — the pointer is the subject: "The former is faster."), or
    followed by an unknown word whose object is the other side
    ("The latter outshines the other." — the shape, not the verb list,
    proves the pointer is the subject, Run 41),
    "noun" (followed by a noun naming the side itself: "The second
    model is safer."), "preceded" (the object of a comparison, with no
    follower of its own: "faster than the latter"), or "" (not a pointer
    at a side at all: a step in a sequence — "The first step ...", a
    role — "The former CEO ...").

    Up to two adverbs may sit between the pointer and its follower
    ("The latter clearly outshines the other.", "The former really is
    faster." — Run 42): they are skipped before the follower is read,
    both before a parenthetical contrast ("The latter clearly, unlike
    the former, is faster.") and after one ("The latter, unlike the
    former, clearly is faster."). A third adverb fails closed, like any
    unknown follower. An adverb the curated list does not know is
    still skipped when it looks like one (Run 43 — the "-ly" fallback:
    "The latter unambiguously outshines the other.", "The former
    undeniably is faster."). The fallback never fires on the Run 39
    leak controls — "step", "CEO", "employee" do not end in "-ly" —
    and never on a "-ly" noun ("family", "daily", "Kelly"), which the
    exclusion set keeps as the follower; a known "-ly" verb ("rely")
    is never skipped either, so the verb check still reads it.

    Run 44: the list now also holds the non-"-ly" adverbs it did not
    know ("outright", "rather", "already", ...), so those no longer
    fail closed. "rather"/"instead" also let a contrast between the
    pointer and its verb be read through: "The former rather than the
    latter wins." now reads the former's follower as "wins" (the "than
    the latter" clause is skipped the way a parenthetical is), where
    before it read nothing and the latter misread "wins" as its own
    subject, landing the fact on the wrong side (B).

    Run 45: the latter half of that is fixed here — the kind check
    looks BACKWARD for a preceder before it reads the follower. A
    pointer immediately preceded by a contrast preceder ("rather than
    the latter", "instead of the former", "unlike the former",
    "compared with the latter") is the OBJECT of that contrast even
    when the clause's verb follows it ("... wins."): the verb belongs
    to the earlier subject, not to this pointer. Reading the verb
    first misread the object as a second subject, so both pointers
    fired as subjects and the fact landed shared. The two-word
    lookback only fires on a preceder right before the pointer, so a
    real subject after a fronted phrase is untouched — in "More than
    the former, the latter wins." the latter is not preceded by a
    preceder ("former", "the" are the last two words), so it still
    reads "wins" as its verb. Together with the Run 45 aggregation
    change in ``_fact_side_detail`` (one subject pointer attributes
    even when an object pointer names the other side), the true
    subject is now recovered: "The former rather than the latter
    wins." is side A, "The latter, unlike the former, is faster."
    is side B.

    Run 46: the same shape in the "in X of" substitution family —
    "in place of" and "in lieu of". The kind check now looks back
    three words for them as well, and the first pointer reads through
    the phrase to its verb ("The former in place of the latter
    wins." is side A, "The latter in lieu of the former wins." is
    side B). The three-word lookback only fires on the phrase right
    before the pointer, so a fronted phrase ("In place of the former,
    the latter wins.") still leaves the latter its subject. Both
    phrases are comparative markers too (see
    ``_COMPARATIVE_MARKERS``), so an ordinal fact whose only marker
    is the phrase itself ("The first in place of the second runs.")
    consults its ordinals, and the clause scrub
    (``_POINTER_CLAUSE_PRECEDER``) strips the phrase from object-only
    facts before the semantic pass scores them — level 2 and the
    semantic pass agree, as ever.

    Run 47: "in preference to" — the same three-word shape in a
    different family (preference, not substitution), and the same
    bug the probe measured before the change: "The former in
    preference to the latter wins." landed on the WRONG side (B),
    the latter misreading "wins" as its own subject while the former
    read nothing. It joins the three-word lookback, the forward
    parenthetical skip, the markers and the clause scrub, all in the
    same places — "The former in preference to the latter wins."
    is side A, "The latter in preference to the former wins." is
    side B, and "The first in preference to the second runs." (whose
    only marker is the phrase itself) consults its ordinals. A
    fronted phrase ("In preference to the former, the latter wins.")
    still leaves the latter its subject: the fronted pointer itself
    is read as the object of its own phrase, while the fact lands
    on B. "preference" collides with no word the gate reads
    (verified programmatically before the edit — not in
    ``_POINTER_VERBS`` / ``_POINTER_NOUNS`` / ``_POINTER_ADVERBS`` /
    ``_POINTER_PRECEDERS`` / ``_POINTER_WORDS`` /
    ``_LY_NON_ADVERBS``), and the existing "prefer" marker does not
    match it (``\\bprefer(?:s|red|ring)?\\b`` needs a word boundary
    after "prefer"), so the phrase needs its own marker entry.

    Run 48: "in favour of" / "in favor of" — the same three-word
    shape in the preference family, British and American spellings
    both, and the same bug the probe measured before the change:
    "The former in favour of the latter wins." landed on the WRONG
    side (B), the latter misreading "wins" as its own subject while
    the former read nothing. Both spellings join the three-word
    lookback, the forward parenthetical skip, the markers and the
    clause scrub, all in the same places — "The former in favour of
    the latter wins." is side A, "The latter in favor of the former
    wins." is side B, and "The first in favour of the second runs."
    (whose only marker is the phrase itself) consults its ordinals.
    A fronted phrase ("In favour of the former, the latter wins.")
    still leaves the latter its subject: the fronted pointer itself
    is read as the object of its own phrase, while the fact lands
    on B. "favour" / "favor" collide with no word the gate reads
    (verified programmatically before the edit — not in
    ``_POINTER_VERBS`` / ``_POINTER_NOUNS`` / ``_POINTER_ADVERBS`` /
    ``_POINTER_PRECEDERS`` / ``_POINTER_WORDS`` /
    ``_LY_NON_ADVERBS``), and no existing marker matches either
    spelling, so each needs its own marker entry.

    Run 49: "as opposed to" — the same three-word shape, and a
    milder version of the same bug the probe measured before the
    change: "The former as opposed to the latter wins." stayed
    shared, not wrong-side — the latter was already the object
    (the two-word lookback catches it via "opposed" in
    ``_POINTER_PRECEDERS``), but the former read nothing, so no
    subject was recovered. It joins the three-word lookback (belt
    and braces — the backward half already worked), the forward
    parenthetical skip (the half that was actually missing), and
    the markers — "The former as opposed to the latter wins." is
    side A, "The latter as opposed to the former wins." is side B,
    and "The first as opposed to the second runs." (whose only
    marker is the phrase itself) consults its ordinals. The clause
    scrub needed no change: ``_POINTER_CLAUSE_PRECEDER`` already
    writes the phrase out in full, so "It is cheap, as opposed to
    the latter." was already scrubbed and excluded on side B before
    this run (probe-measured). A fronted phrase ("As opposed to
    the former, the latter wins.") still leaves the latter its
    subject: the fronted pointer itself is read as the object of
    its own phrase (kind "preceded", via "opposed"), while the
    fact lands on B. "as" / "opposed" / "to" collide with no word
    the gate reads as a verb or noun (verified programmatically
    before the edit — "opposed" is a preceder, "oppose" is not in
    ``_POINTER_VERBS``, so the skip cannot steal a genuine verb:
    "The former opposed the latter." still lands on A via the Run
    41 shape rule), and no existing marker matches the phrase, so
    it needs its own marker entry.

    Run 50: "in contrast to" — the same three-word shape, and the
    same milder bug the probe measured before the change: "The
    former in contrast to the latter wins." stayed shared — the
    latter was already the object (the two-word lookback catches
    it via "contrast" in ``_POINTER_PRECEDERS``), but the former
    read nothing, so no subject was recovered. It joins the
    three-word lookback (belt and braces — the backward half
    already worked) and the forward parenthetical skip (the half
    that was actually missing) — and NOTHING else: "contrast" is
    already a comparative marker, so an ordinal fact whose only
    marker is the phrase itself ("The first in contrast to the
    second runs.") already consults its ordinals, and
    ``_POINTER_CLAUSE_PRECEDER`` already writes the phrase out in
    full, so "It is cheap, in contrast to the latter." was already
    scrubbed and excluded on side B before this run
    (probe-measured, /tmp/probe_run50_contrast.py). A fronted
    phrase ("In contrast to the former, the latter wins.") still
    leaves the latter its subject: the fronted pointer itself is
    read as the object of its own phrase (kind "preceded", via
    "contrast"), while the fact lands on B. "in" / "contrast" /
    "to" collide with no word the gate reads as a verb or noun
    (verified programmatically before the edit — "contrast" is a
    preceder, "contrasts" stems to nothing in ``_POINTER_VERBS``,
    so the skip cannot steal a genuine verb).

    Run 51: "in comparison to" / "in comparison with" — the same
    three-word shape, and the worst version of the bug yet: the
    fact landed on the WRONG side, not just shared — "The former
    in comparison to the latter wins." was side B, because the
    former read nothing while the latter misread "wins" as its
    own subject ("comparison" is no preceder, so unlike Runs 49
    and 50 the backward half was missing too — probe-measured,
    /tmp/probe_run51_comparison.py). Both phrases join the
    three-word lookback and the forward parenthetical skip — and
    the clause scrub as well, which the earlier phrases already
    had: the scrub did NOT write "in comparison to/with" out, so
    "It is cheap, in comparison to the latter." was neither
    scrubbed nor an object-pointer exclusion (probe-measured:
    scrub returned it unchanged, ``_object_pointer_side`` "").
    No marker entry is needed — "comparison" already is one, so
    an ordinal fact whose only marker is the phrase itself ("The
    first in comparison to the second runs.") already consults
    its ordinals (probe-measured: context True before the change).
    A fronted phrase ("In comparison to the former, the latter
    wins.") still leaves the latter its subject: the fronted
    pointer itself is read as the object of its own phrase (kind
    "preceded", via the three-word lookback), while the fact
    lands on B. "in" / "comparison" / "to" / "with" collide with
    no word the gate reads as a verb or noun (verified
    programmatically before the edit — "comparison" stems to
    nothing in ``_POINTER_VERBS`` / ``_POINTER_NOUNS``; the verb
    is "compare", and "compared" is a preceder, so the skip
    cannot steal a genuine verb: "The former compared the
    latter." still lands on A via the Run 41 shape rule).

    Run 52: the prepositional object — "The former contrasts with
    the latter." stayed shared (Run 51 limitation (9)): "contrasts"
    is no verb the gate reads, and the Run 41 shape rule needed
    the object right after the verb, with "with" sitting between.
    Both halves are fixed here, and the fix is general, not
    per-verb — the shape rule is the Run 41 philosophy, extended
    one word: an unknown verb followed by [preposition, "the",
    pointer/other] proves the pointer is the subject, whatever the
    verb is ("differs from", "clashes with", "competes against",
    "contrasts to"), with up to two adverbs allowed between verb
    and preposition ("contrasts clearly with", "differs greatly
    from") — the same adverb discipline as Run 42. The backward
    half is new too: a pointer immediately after [word,
    preposition] is the OBJECT ("contrasts with the latter" — the
    latter is the object even when the clause's verb follows it:
    "The former contrasts with the latter wins." is side A, not
    shared-"both" and not B). Without it the trailing-verb variant
    went shared (two subjects) instead of A, and the bare variant
    was the only one fixed. The same backward read also repairs a
    pre-existing wrong-side case the probe caught on the way:
    "It is cheap, with the latter close behind." landed on B —
    "close" is a listed verb, so the latter read it as its own
    subject — and is now shared, the object reading winning.
    "in contrast with" joins the three-word family too (Run 50's
    "in contrast to" without its "with" sibling, the way Run 51
    did both variants of "in comparison"): lookback, forward
    skip and clause scrub — "The former in contrast with the
    latter wins." is side A, "It is cheap, in contrast with the
    latter." scrubs to "It is cheap". The marker for the headline
    verb widens with it (``\\bcontrast\\b`` -> ``\\bcontrast\\w*\\b``,
    so "contrasts" supplies ordinal context) plus the same-shaped
    markers for the other verbs the shape now covers ("clash",
    "compet", "vary", "deviate", "diverge" — "differs" already had
    one). "contrast" is deliberately NOT added to
    ``_POINTER_VERBS``: as a noun it follows a pointer too ("The
    former contrast between the two is stark."), and a verb entry
    would newly misattribute that to A — the shape rule reads the
    verb use without touching the noun use, pinned by test. The
    trade-off is the Run 41 one, extended by a preposition: any
    unknown verb in the shape counts, so "The former lives with
    the latter." and "The former eats with the latter." now land
    on A too, the same way "The former hugs the latter." already
    did through the direct-object shape — pinned as the accepted
    trade-off, not a leak. Prepositions are checked as a set
    ("with", "from", "against", "to"); "between"/"among" are not
    in it (they take two objects, not one pointer), and the
    fronted-dative guard holds (see ``_POINTER_PREPOSITIONS``).

    Run 53: the fronted dative with a leading word (Run 52
    limitation (9)) — "And to the latter belongs the prize." went
    shared: the Run 52 backward rule read the latter as the object
    of "to", so no subject was recovered. A verb phrase cannot end
    in a conjunction or discourse adverb, so when the word before
    "to" is one of ``_FRONTED_DATIVE_LEADERS`` ("and", "but", "so",
    "then", "also", "yet", "however", "still", "now", "well",
    "even", "just", "only") the "to" heads a new clause, not the
    object of the clause before it — the pointer is the fronted
    dative and reads its verb ("belongs" is a listed verb, so the
    bare dative already worked). The guard is scoped to "to" on
    purpose: a parenthetical "with" phrase is not a dative, so
    "It is cheap, with the latter close behind." stays shared
    (the Run 52 repair), and "And with the latter comes the prize."
    stays shared too — a fronted "with" phrase, not a dative, and
    out of scope for this run. The preceder and three-word checks
    above already catch "compared to", "in contrast to" and "in
    comparison to", so no genuine object is ever lost here — "The
    former gives the prize to the latter." still reads the latter
    as the object, because "prize" is no leader. "belong" also
    joins ``_COMPARATIVE_MARKERS`` (the verb is the marker, the
    Run 52 pattern), so an ordinal dative whose only marker is
    the verb ("To the second belongs the prize.", "And to the
    second belongs the prize.") consults its ordinals — the bare
    ordinal was shared before this run for want of context alone
    (probe-measured, /tmp/probe_run53_dative.py). A two-clause
    fact now reads both its subjects, so "The former wins, and to
    the latter belongs the prize." goes shared-"both" (was A by
    misreading the latter as an object) — the honest reading for
    two claims about two sides, pinned by test.

    Run 54: the fronted "with" phrase (Run 53 limitation (9)) —
    "And with the latter comes the prize." went shared: the Run 52
    backward rule read the latter as the object of "with", so no
    subject was recovered. The Run 53 leader guard was scoped to
    "to" on purpose, so "with" needs its own half: a leader word
    before "with" says the phrase starts a new clause, and the
    follower after the pointer says whether it is a fronted
    accompaniment ("comes the prize" — a whole clause about the
    pointer) or a parenthetical ("close behind" — the Run 52
    repair). Both halves are needed: the leader alone would rescue
    a genuine object ("The former contrasts with the latter wins
    the prize." — "contrasts" is no leader, so it stays side A),
    and the follower alone would rescue a parenthetical ("It is
    cheap, and with the latter close behind." — "close" is a listed
    verb, but "behind" is no article, so it stays shared). The
    follower is read after the adverb and parenthetical skips, so
    "And with the latter clearly comes the prize." and "And with
    the latter, unlike the former, comes the prize." read through
    too — the two skips move above the backward rule for that
    (behaviour-neutral: the rule only ever returns early, discarding
    them). "come" / "arrive" / "go" (and "came" / "went") join
    ``_COMPARATIVE_MARKERS`` as the fronted construction itself
    ("with the second comes the prize.") — NOT as bare verbs, so
    "The first comes home." stays shared. The same run rescues a
    fronted dative behind a prepositional lead-in: "In the end, to
    the latter belongs the prize." — a comma or semicolon right
    before "to" ends the previous clause, so the "to" heads a new
    one; the guard is scoped to "to" and to the punctuation
    immediately before it ("The former, in the end, gave the prize
    to the latter." still reads the latter as the object, because
    the comma is not before "to"). A two-clause fact reads both its
    subjects, the Run 53 way ("The former wins, and with the latter
    comes the prize." goes shared-"both").

    Run 55: the fronted "with" residual edges (Run 54 limitation
    (9)). (a) A bare-noun object ("And with the latter comes
    victory.") now reads through ``_is_fronted_accompaniment`` — a
    bare noun after the verb is the object, unless it is one of the
    adverbials / particles / prepositions in
    ``_FRONTED_ACCOMPANIMENT_NON_NOUNS`` ("comes home", "comes
    today", "close behind" — the Run 52 repair still holds). (b) An
    unknown verb ("And with the latter outshines the prize.") now
    reads too — the Run 41 shape argument, one clause further out:
    the word is none of the things the gate knows, and the article
    object after it proves the verb slot. (c) "follow" / "appear"
    join the fronted-construction marker, so an ordinal fact in that
    shape ("And with the second follows the prize.") consults its
    ordinals — the kind gate already read them, the marker was the
    only missing piece. (d) A colon joins the comma/semicolon as a
    clause boundary before "to" ("Note: to the latter belongs the
    prize."), and the same punctuation boundary rescues a fronted
    "with" phrase ("In the end, with the latter comes the prize.")
    — but only when the pointer is followed by its verb, not by a
    closing comma: "The former, with the latter, wins the prize."
    keeps the verb with the former (the Run 52 repair, probe-caught
    while writing this run). An unknown verb in a fronted phrase
    needs the "verb" return as well as the backward-rule exception,
    because the follower checks below only know listed verbs.

    Run 57: the shape rules' verb slot is validated (Run 56
    limitation (9)) — "The former beats the latter, and with the
    former comes the prize." landed shared-"both" instead of side A:
    the conjunction "and" read as the verb slot of the Run 52 rule
    and the latter misread as a second subject. Three guards, one
    idea: a word that cannot be a verb can never be the verb slot.
    (1) The slot itself holds a conjunction or discourse adverb —
    the prepositional rule requires its first word not to be one of
    ``_FRONTED_DATIVE_LEADERS``. (2) The pointer is already the
    direct object of the clause before it — the word right before
    "the <pointer>" is a verb, listed or unknown (the verb list
    cannot know every verb, Run 41), so any word that is none of
    the things the gate knows counts; a leader, a preposition, a
    preceder, another pointer word or "the" before the pointer does
    not. (3) A parenthetical "[leader] <preposition> the <pointer>"
    after the pointer is skipped, so a subject-waiting pointer
    reads the verb after it closes ("The former, and with the
    latter, wins the prize." — the former reads "wins") — gated
    on (2), so an object pointer never reads the verb after the
    phrase. The adverb leaders ("still", "also", ...) are skipped
    before the rules run, so they reach the direct-object rule
    instead — the prior-object guard is what catches them, and the
    leader check is scoped to the prepositional rule so the
    compound subject ("The former and the latter win the prize.")
    still reads shared-"both". The clause-boundary cut keeps the
    guard inside its own sentence, so "X beats Y. The latter
    outshines the other." still lands on B.

    Run 58: the direct-object backward rule (Run 57 limitation (9))
    — "The former beats the latter wins the prize." landed
    shared-"both" instead of side A: the listed-verb check read the
    dangling "wins" as the latter's own subject, although the latter
    is already the direct object of "beats". The fix reuses the
    Run 57 boolean: a pointer that is already the direct object of
    the clause before it ([verb, "the", pointer]) returns
    "preceded" before any follower is read, so the listed-verb and
    noun checks can never resurrect it as a subject. The same
    boolean already gated the shape rules, so the two halves agree
    by construction — and the kind pins Run 57 left at "" for such
    pointers ("The former beats the latter, and with the former
    comes the prize." — the latter) now read "preceded", the fact
    still landing on A. A subordinator before the pointer is NOT
    the verb slot: "that", "whether", "if", "when", "while",
    "before", "after", "because", "although", "though", "unless",
    "until", "since", "as", "whereas" and "once" head a new clause,
    so the pointer after one is that clause's subject ("The former
    said that the latter wins." stays B; "The former wins before
    the latter starts." stays shared-"both"). A complement-taking
    verb is excluded the same way: "knows"/"said"/"claims" take a
    clause, not a direct object, so "Everyone knows the latter
    wins." stays B and "The former said the latter wins." stays
    shared (the no-"that" report has no clause boundary, but the
    verb's class says clause — the safe reading, not a leak). A
    comma right before "the <pointer>" is a boundary too: it ends
    the previous clause, so the pointer opens a new one ("Instead,
    the former wins.", "Meanwhile, the former wins.", "It is cheap,
    the latter wins." — the no-comma form, "Instead the former
    wins.", stays shared: no boundary to read, pinned residual).

    Run 59: the no-comma form reads the word instead of the
    punctuation — a discourse adverbial ("Instead", "Therefore",
    "Clearly", ...) can never be a verb, so the Run 58 residual
    above no longer holds: "Instead the former wins." is side A
    now. Run 60: the same exclusion, one phrase further out — a
    multi-word discourse marker ("in fact", "on the other hand",
    "for example", ...) can never be a verb either, so "In fact
    the former wins." is side A too; bare "in contrast" / "by
    contrast" read the same way (the real contrast phrase always
    carries "to" / "with").

    Run 66: a time adverbial between the pointer and its verb is
    skipped — one helper (``_skip_time_adverbial``), two sites.
    In the fronted accompaniment ("And with the latter last week
    wins the prize.") the phrase is skipped inside
    ``_is_fronted_accompaniment`` before the verb slot is read,
    with adverbs and one parenthetical contrast re-tried after
    it; in the plain form ("The latter yesterday wins the prize.")
    the same skip runs right before the follower checks below.
    Only "last week" ever worked in the plain form before, and
    only by accident ("last" is a listed verb). A noun after the
    phrase reads the way its no-time twin does ("The former
    yesterday model wins." reads "noun", "The former yesterday
    step wins." stays shared), and a pointer that is already the
    direct object
    of the clause before it is never resurrected (the backward
    rule above already returned "preceded"). The fronted-shape
    marker carries the same slot, so ordinals land where pronouns
    do — it is belt and braces there, since the old marker already
    fired on these forms by accident (it read the time word as
    the verb and the real verb as its bare object).

    Run 67: a second inverted clause after the first verb ("And
    with the second outshines, in contrast to the first, comes
    the prize.") — the fronted accompaniment reads one clause
    further out: the second verb + its object is a second clause
    about the same pointer, its subject elided, so the pointer is
    the subject of the first clause and the elided accompaniment
    of the second. The verb slot and its object are proven the
    same way as the first (Run 41/55 shape, denylist included),
    so a denylist word ("last the prize") or a noun ("model wins
    the prize", "family wins the prize") in the second slot still
    fails closed, and a bare second verb ("comes.") the same as a
    bare first verb. The first verb needs its own proof — it has
    no object after it in this shape — so the read only runs when
    it is verb-shaped (a listed verb, or an unknown word carrying
    a verb inflection: "outshines", "trounced", "came"); a bare
    noun there ("CEO wins the prize", "CEO, wins the prize")
    still fails closed, the Run 55/62/63/64 pins. A plural
    role-noun ("employees", "steps") still reads as a verb — its
    stem is no noun the gate knows — a known hole, pinned by
    test, for a later run's role-noun set. The marker needs no new
    slot: it already fires on every form the gate now reads
    (probe-measured — the bare-object arm reads the second verb,
    and its deny set is exactly the denylist the verb check
    consults, so the two cannot drift apart; a marker that fires
    where the gate fails closed changes nothing). A fact with a
    second clause AND a clause about the other side now reads
    both its subjects, the Run 53 way ("And with the latter
    outshines, comes the prize, and the former wins." goes A to
    shared-"both"). A time adverbial before the second verb
    ("outshines, yesterday comes the prize") and a parenthetical
    after it ("comes, unlike the former, the prize") are further
    positions and still fail closed.

    A parenthetical contrast is skipped: in "The latter, unlike the
    former, is faster." the word after "the latter" is "unlike", but the
    pointer's real follower is the verb after the parenthetical closes
    ("is"), so the kind is "verb" — without the skip the latter would
    never fire and the fact would land on the wrong side (A).

    The preceder check runs FIRST (Run 45): before the follower is
    read at all, the words before the pointer are checked for a
    contrast preceder — see the Run 45 paragraph above."""
    words_before = re.findall(r"[a-z0-9]+", text[: match.start()])
    # Run 60: bare "in contrast" / "by contrast" is a sentence
    # discourse marker, not the contrast phrase — the real phrase
    # always carries "to" / "with" ("in contrast to the latter",
    # caught by the three-word list below), so a pointer right after
    # bare "in contrast" is the subject of its own clause ("In
    # contrast the former wins." is side A). Without this the
    # two-word lookback reads "contrast" as the preceder and the
    # fact stays shared — the same misread the multi-word markers
    # below fix in the backward rule. The exclusion is scoped to
    # the exact pair, so "in contrast to" / "in contrast with"
    # still read the pointer as the object (their last two words
    # are ["contrast", "to"] / ["contrast", "with"]).
    if (
        any(w in _POINTER_PRECEDERS for w in words_before[-2:])
        and words_before[-2:] not in (["in", "contrast"], ["by", "contrast"])
    ):
        return "preceded"
    # "instead of" is a contrast phrase too, but neither word is a
    # preceder on its own — "of" is far too common, and bare "instead"
    # heads sentence-initial discourse ("Instead, the former wins.")
    # where the pointer IS the subject — so it is checked as a pair.
    if len(words_before) >= 2 and words_before[-2:] == ["instead", "of"]:
        return "preceded"
    # "in place of" / "in lieu of" are three-word contrast phrases
    # (Run 46) — same shape, same guard: only when the phrase sits
    # immediately before the pointer. A fronted phrase ("In place of
    # the former, the latter wins.") leaves other words between the
    # phrase and the pointer, so it never fires there. Run 47: "in
    # preference to" joins them — same three-word shape, different
    # family (preference, not substitution). Run 48: "in favour of"
    # / "in favor of" join them too — same three-word shape,
    # preference family, British and American spellings both.
    # Run 49: "as opposed to" joins them too — same three-word
    # shape. Its backward half already worked before this run: the
    # two-word lookback above catches it via "opposed" in
    # ``_POINTER_PRECEDERS`` (probe-measured: the latter's kind was
    # already "preceded"), so the three-word entry here is belt and
    # braces — the list now names every contrast phrase in one
    # place, and stays correct if the preceder set ever changes.
    # Run 50: "in contrast to" joins them too — same three-word
    # shape, same belt-and-braces entry: the two-word lookback
    # already catches it via "contrast" in ``_POINTER_PRECEDERS``
    # (probe-measured: the latter's kind was already "preceded").
    # Run 51: "in comparison to" / "in comparison with" join them
    # too — same three-word shape, but this time the entry is NOT
    # belt and braces: "comparison" is no preceder ("compared" is,
    # "comparison" is not), so without it the latter is not the
    # object at all — it reads the clause's verb as its own subject
    # and the fact lands on the WRONG side (probe-measured:
    # "The former in comparison to the latter wins." -> B, kind of
    # the former "", kind of the latter "verb").
    # Run 52: "in contrast with" joins them too — the "with"
    # sibling Run 50 never added (the backward half already worked
    # via "contrast" in the preceders, so this entry is belt and
    # braces; the forward skip is the half that was missing).
    # Run 64: the list lives in ``_POINTER_CONTRAST_PHRASES_3`` now
    # (same ten phrases) so the preceder check, the forward skip
    # and the parenthetical skip cannot drift apart.
    if len(words_before) >= 3 and words_before[-3:] in _POINTER_CONTRAST_PHRASES_3:
        return "preceded"
    # The follower is read before the backward rule now (Run 54):
    # the fronted-"with" exception below needs it, and the
    # parenthetical skip needs to run before the exception reads the
    # verb ("And with the latter, unlike the former, comes the
    # prize."). Behaviour-neutral: the rule only ever returns early,
    # discarding ``words_after`` — the preceder checks above still
    # run first, and every check below sees the same list as before.
    words_after = re.findall(r"[a-z0-9]+", text[match.end():])
    # Run 64: one parenthetical contrast is skipped here, whatever
    # its shape — a single preceder ("unlike the former"), a
    # multi-word phrase ("in contrast to the former", "compared
    # with the former", "instead of the former") or "the other"
    # ("unlike the other") — via the same helper the post-verb
    # position in ``_is_fronted_accompaniment`` uses, so the two
    # positions can never disagree. The skip runs before the
    # backward rule below: without it the rule reads the pointer as
    # the object of "with" and the fact stays shared. The phrase is
    # tried before the adverbs are skipped, for the same reason as
    # in ``_is_fronted_accompaniment`` — "instead" is an adverb
    # too, so the adverb skip would eat the head of "instead of
    # the <pointer>" and leave "of" to misread as the verb. When no
    # phrase is at the head, the adverbs are skipped and the phrase
    # is tried once more — still at most one parenthetical.
    skipped = _skip_parenthetical_contrast(words_after)
    if skipped is words_after:
        skipped = _skip_parenthetical_contrast(_skip_pointer_adverbs(words_after))
    words_after = skipped
    # Run 52: a pointer immediately after [word, preposition] is
    # the object of the clause before it — "contrasts with the
    # latter", "differs from the latter", "competes against the
    # latter". The word before the preposition is not checked (the
    # verb list cannot know every verb — Run 41), and the rule
    # needs two words before the pointer, so a fronted dative
    # ("To the latter belongs the prize.") still reads its verb.
    # "the" right before the preposition cannot happen in a real
    # clause ("... the with the latter"), but the guard keeps the
    # rule from ever firing on a bare "the" follower.
    # Run 53: one exception — a fronted dative with a leading word.
    # "And to the latter belongs the prize." was the one miss: the
    # rule read the latter as the object of "to", so no subject was
    # recovered and the fact went shared. A verb phrase cannot end
    # in a conjunction or discourse adverb, so when the word before
    # "to" is one of ``_FRONTED_DATIVE_LEADERS`` the "to" heads a
    # new clause, not the object of the clause before it — the
    # pointer is the fronted dative and reads its verb ("belongs").
    # Scoped to "to" on purpose: "with" keeps the Run 52 repair
    # ("It is cheap, with the latter close behind." stays shared),
    # and the preceder / three-word checks above already catch
    # "compared to", "in contrast to" and "in comparison to"
    # before this runs, so no genuine object is ever lost here.
    # Run 54: two more exceptions. (1) A fronted "with" phrase
    # with a leading word — "And with the latter comes the prize."
    # was the Run 53 miss: the rule read the latter as the object
    # of "with". A leader before "with" says the phrase starts a
    # new clause, and ``_is_fronted_accompaniment`` says whether
    # the follower is a whole clause about the pointer ("comes the
    # prize") or a parenthetical ("close behind"). Both halves are
    # needed: without the leader, "The former contrasts with the
    # latter wins the prize." would be rescued wrongly (its latter
    # is a genuine object, and "wins the prize" belongs to the
    # former); without the follower check, "It is cheap, and with
    # the latter close behind." would be rescued wrongly (its latter
    # is the Run 52 parenthetical). (2) A fronted dative behind a
    # prepositional lead-in — "In the end, to the latter belongs
    # the prize." A comma or semicolon right before "to" ends the
    # previous clause, so the "to" heads a new one; the check reads
    # the raw text before the pointer match (punctuation is stripped
    # from ``words_before``), and is scoped to "to" and to the
    # punctuation immediately before it — "The former, in the end,
    # gave the prize to the latter." still reads the latter as the
    # object, because the comma there is not before "to".
    # Run 55: the residual edges. (a) The bare-noun object and the
    # unknown verb now read through ``_is_fronted_accompaniment``
    # ("comes victory", "outshines the prize" — see the helper) —
    # and the unknown verb needs the "verb" return after this rule
    # as well, because the follower checks below only know listed
    # verbs and the "the other" shapes. (b) A colon joins the
    # comma/semicolon as a clause boundary before "to" ("Note: to
    # the latter belongs the prize.") — a colon immediately before
    # "to" can only end the clause before it, and the ``\s*`` means
    # a time ("10:30 to the latter ...") never matches. (c) The same
    # punctuation boundary rescues a fronted "with" phrase too
    # ("In the end, with the latter comes the prize.") — but only
    # when the pointer is followed by its verb, not by a closing
    # comma: "The former, with the latter, wins the prize." has a
    # comma before "with" too, and the verb there belongs to the
    # former, not the latter (probe-caught regression, fixed with
    # the close guard below — the Run 52 repair). The leader half
    # needs no such guard: "And with the latter, unlike the former,
    # comes the prize." has a comma after the pointer too, and the
    # parenthetical skip above already read through it.
    # Run 56: the close guard is now shared by both halves and
    # reads the clause, not just the comma. A comma after the
    # pointer closes the "with" phrase ONLY when the clause before
    # it already has a comparative pointer as its subject that is
    # still waiting for its verb — "The former, with the latter,
    # wins the prize." (Run 52 repair) and the leader-half hole
    # "The former, and with the latter, wins the prize." (Run 55
    # limitation (9)). When no such subject is waiting, the comma
    # is only a pause or opens a parenthetical contrast, so "In the
    # end, with the latter, comes the prize." and "Note: with the
    # latter, unlike the former, comes the prize." now land on
    # their pointer, and "The former wins, with the latter, comes
    # the prize." reads as two clauses (shared-"both", the Run 53
    # way). The parenthetical skip needs no special case here: a
    # skipped contrast proves nothing about whose verb follows —
    # the waiting subject before "with" is what decides.
    # Whether this pointer heads a fronted "with" phrase that starts
    # a new clause (Run 54 leader half + Run 55 punctuation half):
    # shared by the backward rule below and the "verb" return after
    # it, so the two can never disagree about what the phrase is.
    _with_fronted = (
        len(words_before) >= 2
        and words_before[-1] == "with"
        and words_before[-2] != "the"
        and (
            words_before[-2] in _FRONTED_DATIVE_LEADERS
            or re.search(r"[,;:]\s*with\s*$", text[: match.start()])
        )
        and not (
            re.match(r"\s*[,;]", text[match.end():])
            and _has_verbless_pointer_subject(text[: match.start()])
        )
    )
    if (
        len(words_before) >= 2
        and words_before[-1] in _POINTER_PREPOSITIONS
        and words_before[-2] != "the"
        and not (
            words_before[-1] == "to"
            and words_before[-2] in _FRONTED_DATIVE_LEADERS
        )
        and not (_with_fronted and _is_fronted_accompaniment(words_after))
        and not (
            words_before[-1] == "to"
            and re.search(r"[,;:]\s*to\s*$", text[: match.start()])
        )
    ):
        return "preceded"
    # Run 55: a fronted "with" phrase whose follower is a whole
    # clause about the pointer is the subject of that clause even
    # when the verb is one the list does not know ("And with the
    # latter outshines the prize."). The backward rule above already
    # let it through; without this the kind would fall to "" — the
    # follower checks below only know listed verbs and the
    # "the other" shapes — and the fact would stay shared. The
    # accompaniment check is the whole proof here: a parenthetical
    # ("close behind") or a bare fragment ("comes.") never reaches
    # this line, and a listed verb reaches the same "verb" through
    # the check below, so this changes nothing for those.
    if _with_fronted and _is_fronted_accompaniment(words_after):
        return "verb"
    # The "in X of" phrases are parenthetical contrasts too (Run 46):
    # in "The former in place of the latter wins." the first pointer's
    # real follower is the verb after the phrase closes ("wins"), so
    # the phrase is skipped the same way — with adverbs re-skipped
    # after it, so "... clearly wins." reads through as well. Run 47:
    # "in preference to" is skipped the same way ("in preference to
    # the latter" is five words, like the other two). Run 48: "in
    # favour of" / "in favor of" are skipped the same way too.
    # Run 49: "as opposed to" is skipped the same way — "as opposed
    # to the latter" is five words too. This is the half that was
    # actually missing: the backward check already made the latter
    # the object (via "opposed" in the preceders), but the former
    # read nothing, so the fact stayed shared; skipping the phrase
    # lets the former read "wins" and recover the subject. "opposed"
    # is a preceder, not a verb ("oppose" is not in
    # ``_POINTER_VERBS``), so the skip can never steal a genuine
    # verb — "The former opposed the latter." still lands on A via
    # the Run 41 shape rule ("opposed" followed by "the latter"),
    # pinned by test.
    # Run 50: "in contrast to" is skipped the same way — "in
    # contrast to the latter" is five words too, and again this is
    # the half that was actually missing: the backward check already
    # made the latter the object (via "contrast" in the preceders),
    # but the former read nothing, so the fact stayed shared.
    # "contrast" is a preceder, not a verb ("contrasts" stems to
    # nothing in ``_POINTER_VERBS``), so the skip can never steal a
    # genuine verb.
    # Run 51: "in comparison to" / "in comparison with" are skipped
    # the same way — "in comparison to the latter" is five words
    # too, and here BOTH halves were missing: the backward check
    # did not make the latter the object either ("comparison" is no
    # preceder), so without the skip the former read nothing AND the
    # latter misread "wins" as its own subject — the fact landed on
    # the wrong side, not just shared. "comparison" is not a verb
    # ("comparison" stems to nothing in ``_POINTER_VERBS`` — the
    # verb is "compare", and "compared" is a preceder, not a phrase
    # word), so the skip can never steal a genuine verb: "The
    # former compared the latter." still lands on A via the Run 41
    # shape rule, pinned by test.
    # Run 52: "in contrast with" is skipped the same way — the
    # "with" sibling Run 50 never added (the backward half already
    # worked via "contrast" in the preceders, but the former read
    # nothing, so the fact stayed shared).
    if (
        len(words_after) >= 5
        and words_after[0:3] in _POINTER_CONTRAST_PHRASES_3
        and words_after[3] == "the"
        and words_after[4] in _POINTER_WORDS
    ):
        words_after = _skip_pointer_adverbs(words_after[5:])
    # Run 57: the shape rules below prove the pointer is the
    # subject from the sentence's shape — but the shape is only
    # proof when the pointer is not already the direct object of
    # the clause before it. The word right before "the <pointer>"
    # is a verb — and the verb list cannot know every verb
    # (Run 41), so ANY word that is none of the things the gate
    # knows counts: a listed verb ("beats") and an unknown one
    # ("trounces") alike. A leader before the pointer does NOT
    # count — it joins, so "It is cheap, and the latter
    # contrasts with the former." is still side B (the latter
    # IS the subject there); a preposition or preceder was
    # already returned as "preceded" above, another pointer word
    # cannot be a verb, and "the" means the pointer opens its
    # clause ("The latter, with the former, wins." stays B —
    # the Run 52 repair). The text is cut at the last clause
    # boundary (``[.!?;:]`` — the Run 55 colon precedent, the
    # Run 56 sentence precedent), so a word in an earlier
    # sentence ("X beats Y. The latter outshines the other.")
    # or a label ("Note: the latter contrasts with the
    # former.") never counts as the verb before this pointer.
    # The one boolean gates the direct-object rule below, the
    # parenthetical skip and both shape rules, so they can never
    # disagree about what the pointer is.
    # Run 58: the clause-heads above are excluded too — a
    # subordinator ("that", "before", "because", ...) can never be a
    # verb, so a pointer after one is the subject of its own clause,
    # not the object of the clause before it. Without this the
    # direct-object rule below would newly misread "The former said
    # that the latter wins." (B -> shared) and "The former wins
    # before the latter starts." (shared -> A) — probe-measured.
    # Run 58: a complement-taking verb is excluded the same way —
    # "knows"/"said"/"claims" take a clause, not a direct object,
    # so the pointer after one is the subject of that clause
    # ("Everyone knows the latter wins." stays B). The exclusion
    # lives in this shared boolean on purpose: the shape rules
    # inherit the correction too, so a complement clause's shape
    # ("The former knows the latter outshines the other.") reads
    # the latter as a subject, the honest two-clause reading.
    # Run 58: a comma right before "the <pointer>" ends the
    # previous clause, so the pointer opens a new one — the word
    # before the comma cannot be its verb. Without this every
    # sentence-initial discourse adverbial broke ("Instead, the
    # former wins.", "Meanwhile, the former wins.", "Clearly, the
    # former wins." — probe-measured, /tmp/probe_run58d_discourse.py:
    # 19 of 22 missed, all the same shape). The comma is read off
    # the raw text, not the word list: it anchors at the end, so a
    # comma anywhere earlier never matters, and a comma AFTER the
    # pointer ("The former beats the latter, wins the prize.")
    # still leaves the latter its object — the comma there is not
    # before "the".
    # Run 59: the no-comma form reads the word instead of the
    # punctuation — a discourse adverbial ("Instead", "Therefore",
    # "Clearly", ...) can never be a verb, so
    # ``_POINTER_DISCOURSE_ADVERBIALS`` is excluded the same way the
    # subordinators are ("Instead the former wins." is side A now;
    # the Run 58 residual pin flips). The exclusion also repairs the
    # mid-sentence two-clause form ("The former wins, instead the
    # latter fails." reads both subjects now, shared-"both") and the
    # complement-clause form ("The guide said instead the latter
    # wins." is side B) — probe-measured, /tmp/probe_run59_discourse.py.
    # Run 60: the same exclusion, one phrase further out — a
    # multi-word discourse marker ("in fact", "on the other hand",
    # "for example", ...) can never be a verb either, so
    # ``_clause_ends_with_discourse_marker`` excludes the phrase
    # the way the single words are excluded above ("In fact the
    # former wins." is side A now; the Run 59 residual pin flips).
    # The exclusion lives in this shared boolean on purpose, so the
    # direct-object rule, both shape rules and the parenthetical
    # skip all inherit it at once — and it repairs the same two
    # forms ("The former wins, in fact the latter fails." reads
    # both subjects now, shared-"both"; "The guide said in fact
    # the latter wins." is side B) — probe-measured,
    # /tmp/probe_run60_markers.py. "in contrast" / "by contrast"
    # need no entry here: "contrast" is already a preceder, so the
    # boolean already returns False for them — what blocked them
    # was the two-word preceder lookback above.
    _clause_before = re.split(r"[.!?;:]", text[: match.start()])[-1]
    _words_in_clause = re.findall(r"[a-z0-9]+", _clause_before)
    _pointer_is_prior_object = (
        len(_words_in_clause) >= 1
        and _words_in_clause[-1] not in _FRONTED_DATIVE_LEADERS
        and _words_in_clause[-1] not in _POINTER_PREPOSITIONS
        and _words_in_clause[-1] not in _POINTER_PRECEDERS
        and _words_in_clause[-1] not in _POINTER_WORDS
        and _words_in_clause[-1] not in _POINTER_SUBORDINATORS
        and _words_in_clause[-1] not in _POINTER_DISCOURSE_ADVERBIALS
        and not (_word_stems(_words_in_clause[-1]) & _POINTER_COMPLEMENT_VERBS)
        and not re.search(r",\s*$", text[: match.start()])
        and _words_in_clause[-1] != "the"
        and not _clause_ends_with_discourse_marker(_words_in_clause)
    )
    # Run 58: the direct object — a pointer immediately after [verb,
    # "the"] is the object of the clause before it ("beats the
    # latter"), so the verb after it belongs to the earlier subject,
    # not to this pointer: "The former beats the latter wins the
    # prize." is side A, not shared-"both". The Run 52 prepositional
    # rule's sibling — its docstring already named this shape — and
    # it reuses the same ``_pointer_is_prior_object`` boolean the
    # Run 57 shape rules already share, so the listed-verb and noun
    # checks below can never disagree with them about what the
    # pointer is. A noun follower reads as the object too ("The
    # former beats the latter model." is side A), and a pointer
    # with no subject before it falls through to unattributed, so
    # "The guide beats the latter wins the award." is shared and
    # the semantic pass may still exclude B (the Run 40 design).
    # A complement-taking verb never fires the rule — "knows" /
    # "said" / "claims" take a clause, so the pointer after one is
    # that clause's subject ("Everyone knows the latter wins."
    # stays B; "The former said the latter wins." stays shared) —
    # see ``_POINTER_COMPLEMENT_VERBS`` and the guard above.
    if _pointer_is_prior_object:
        return "preceded"
    # Run 57: a parenthetical "[leader] <preposition> the
    # <pointer>" after the pointer is skipped the way the contrast
    # phrases above are — the pointer's real follower is the verb
    # after it closes ("The former, and with the latter, wins the
    # prize." — the former reads "wins", not the shape). Gated on
    # the guard above: a pointer that already has its verb must
    # not read the verb after the phrase either ("The former
    # beats the latter, and with the former comes the prize." —
    # the latter is the object of "beats"; "comes" belongs to the
    # former). Up to two adverbs may sit between leader and
    # preposition ("and clearly with the latter"), skipped with
    # the Run 42 discipline; the "other" counts as the pointer
    # here, the same as in the shape rules below.
    _lead = words_after[1:] if words_after and words_after[0] in _FRONTED_DATIVE_LEADERS else words_after
    _lead = _skip_pointer_adverbs(_lead)
    if (
        not _pointer_is_prior_object
        and len(_lead) >= 3
        and _lead[0] in _POINTER_PREPOSITIONS
        and _lead[1] == "the"
        and (_lead[2] in _POINTER_WORDS or _lead[2] in ("other", "others"))
    ):
        words_after = _skip_pointer_adverbs(_lead[3:])
    # Run 64: a contrast phrase may follow the parenthetical just
    # skipped ("The former, and with the latter, in contrast to the
    # former, wins the prize.") — the verb after it is still this
    # pointer's, so the phrase is skipped the same way, under the
    # same gate. Without it the former reads nothing there and the
    # fact stays shared, while the single-word twin ("..., unlike
    # the former, wins ...") reads "wins" through the shape rule
    # below. The same call also repairs the plain forward form
    # ("The former, instead of the latter, wins." — the forward
    # skip above names only the three-word phrases).
    if not _pointer_is_prior_object:
        words_after = _skip_parenthetical_contrast(words_after)
    # Run 66: a time adverbial may sit between the pointer and its
    # follower in the plain form too ("The latter yesterday wins
    # the prize.") — skipped the same way as in the fronted
    # accompaniment, with a parenthetical contrast re-tried after
    # it and adverbs re-skipped, the Run 64 discipline. Only "last
    # week" ever worked here before, and only by accident ("last"
    # is a listed verb, so the gate read it as the verb and "week"
    # as its bare object, never reading "wins" — the Run 65
    # pattern). The re-try after the time phrase also reads through
    # a contrast phrase ("The former yesterday in contrast to the
    # latter wins." is side A, the no-time twin's reading — the
    # phrase sits between the subject and its verb, which is a
    # parenthetical position). The direct-object rule above already
    # returned "preceded" for a pointer that is an object, so the
    # skip can never resurrect one ("The former beats the latter
    # last week wins the prize." stays side A). A noun after the
    # phrase still fails closed the way it did after an adverb
    # ("The former yesterday model wins." reads "noun", the
    # no-time twin's reading; "The former yesterday step wins."
    # stays shared).
    _timed = _skip_time_adverbial(words_after)
    if _timed is not words_after:
        _timed = _skip_parenthetical_contrast(_timed)
        _timed = _skip_pointer_adverbs(_timed)
        words_after = _timed
    if words_after:
        stems = _word_stems(words_after[0])
        if stems & _POINTER_VERBS:
            return "verb"
        if stems & _POINTER_NOUNS:
            return "noun"
        # Structural rule (Run 41): the verb list cannot know every
        # verb, but the sentence's shape can still prove the pointer
        # is the subject — "The latter outshines the other." The word
        # after the pointer is followed by "the other" / "the latter"
        # as its object, and that object can only refer to the
        # compared-against side, so whatever sits in the verb slot,
        # the pointer is the subject of a comparison between the two
        # sides. "The former CEO praised the tool." does not match —
        # "praised" is not followed by "the other" — and neither does
        # "The first step needs more time." ("needs" is not followed
        # by "the other" either), so the Run 39 leak controls still
        # hold. An adverb between pointer and verb no longer blocks
        # the rule (Run 42): it is skipped above, so "The latter
        # clearly outshines the other." reads the shape on "outshines".
        # Run 57: the shape rules below prove the pointer is the
        # subject from the sentence's shape — but only when the
        # pointer is not already the direct object of the clause
        # before it (``_pointer_is_prior_object``, computed above
        # with the parenthetical skip). Both rules share the one
        # boolean, so they can never disagree about what the
        # pointer is.
        if (
            len(words_after) >= 3
            and words_after[1] == "the"
            and (words_after[2] in _POINTER_WORDS or words_after[2] in ("other", "others"))
            and not _pointer_is_prior_object
        ):
            return "verb"
        # Structural rule, prepositional object (Run 52): the same
        # shape with one preposition between verb and object —
        # "The former contrasts with the latter.", "The former
        # differs from the latter.", "The former competes against
        # the latter." The verb is unknown to the list, but the
        # object can only refer to the compared-against side, so
        # the pointer is the subject — the Run 41 argument, one
        # word further out. Up to two adverbs may sit between verb
        # and preposition ("contrasts clearly with", "differs
        # greatly from"), skipped the same way as between pointer
        # and verb (Run 42 discipline). "between"/"among" are not
        # in ``_POINTER_PREPOSITIONS``: they take two objects, not
        # one pointer ("The former contrast between the two is
        # stark." stays shared — and "contrast" is deliberately
        # NOT a listed verb, so the noun use never reads as one).
        # The Run 39 leak controls still hold: a noun in the
        # follower slot ("CEO", "step") never reaches this branch,
        # because the verb/noun checks above already returned "".
        # Run 57: the verb slot itself is validated too — a
        # conjunction or discourse adverb (``_FRONTED_DATIVE_LEADERS``)
        # can never be a verb, so [leader, preposition, "the",
        # pointer] is never a verb phrase of this pointer ("The
        # former beats the latter, and with the former comes the
        # prize." — the Run 56 pin: the conjunction "and" read as
        # the verb slot and the latter misread as a second subject).
        # Scoped to this rule on purpose: in the direct-object rule
        # above the same word joins two subjects ("The former and
        # the latter win the prize." is shared-"both", and the
        # leader is doing that joining, not pretending to be a
        # verb — pinned by test). The adverb leaders never reach
        # this check — the initial skip above already read through
        # them ("still with the former" fires the rule above, not
        # this one) — so the check only ever sees the pure
        # conjunctions and discourse markers that can never be a
        # verb before a preposition.
        rest = _skip_pointer_adverbs(words_after[1:])
        if (
            len(rest) >= 3
            and words_after[0] not in _FRONTED_DATIVE_LEADERS
            and rest[0] in _POINTER_PREPOSITIONS
            and rest[1] == "the"
            and (rest[2] in _POINTER_WORDS or rest[2] in ("other", "others"))
            and not _pointer_is_prior_object
        ):
            return "verb"
    # No follower proved the pointer a side, and the preceder check at
    # the top already ruled out the object use — not a pointer at all.
    return ""


def _pointer_role(text: str, match: "re.Match[str]", context_ok: bool) -> str:
    """What a pointer match contributes: "subject" (it names its side),
    "object" (it names the other side as the thing compared against —
    it can only ever make a fact shared, never attribute it alone), or
    "" (not a pointer at a side). A noun follower is weaker evidence
    than a verb one, so it needs comparative context to count —
    "The former model was released." has none, so it stays shared;
    ordinals are context-gated by their caller anyway, so ``context_ok``
    is always True for them."""
    kind = _pointer_use_kind(text, match)
    if kind in ("verb", "preceded"):
        return "subject" if kind == "verb" else "object"
    if kind == "noun" and context_ok:
        return "subject"
    return ""


def _pointer_sides(text: str, a: str, b: str) -> "tuple[set, set]":
    """(subject_sides, object_sides) named by comparative pointers in a
    (lowercased) fact: a subject pointer names its side ("The former is
    faster."), an object pointer names the side compared against
    ("faster than the latter"). Ordinals are only consulted inside a
    comparison (Run 38). Every occurrence of a pointer word is
    consulted (Run 69): a word repeated in a later clause — first as
    the object of a parenthetical ("in contrast to the former"), then
    as a subject ("and the former wins") — contributes both roles, so
    the fact lands shared-"both" instead of on the first verb's side;
    a first occurrence that is no pointer at all ("The former CEO ...")
    no longer hides a later real subject. Shared by
    ``_fact_side_detail`` (level 2) and ``_object_pointer_side`` (the
    semantic pass's exclusion, Run 40) so the two can never disagree
    about what a pointer says."""
    context = _has_comparative_context(text)
    subject_sides: set = set()
    object_sides: set = set()
    for pattern, side in _COMPARE_PRONOUNS:
        for m in re.finditer(pattern, text):
            role = _pointer_role(text, m, context)
            if role == "subject":
                subject_sides.add(side)
            elif role == "object":
                object_sides.add(side)
    if context:
        for pattern, side in _COMPARE_ORDINALS:
            for m in re.finditer(pattern, text):
                role = _pointer_role(text, m, True)
                if role == "subject":
                    subject_sides.add(side)
                elif role == "object":
                    object_sides.add(side)
    return subject_sides, object_sides


def _object_pointer_side(fact: str, a: str, b: str) -> str:
    """The one side a fact names as the thing compared against — "a",
    "b", or "" when there is none. "It is cheap, unlike the latter."
    names side B as the object: the fact is NOT about B, so the
    semantic pass may use that as an exclusion (Run 40). "" also when
    the fact carries two object pointers, or a subject pointer as well
    (then level 2 already attributed it, or marked it "both" — the
    semantic pass never sees it, and an exclusion there would be a
    guess, not a deduction)."""
    text = (fact or "").lower()
    subject_sides, object_sides = _pointer_sides(text, a, b)
    if subject_sides or len(object_sides) != 1:
        return ""
    return object_sides.pop()


def _fact_side_detail(fact: str, a: str, b: str, source: str = "") -> "tuple[str, str]":
    """Which side a fact belongs to, and *why*: ("a"/"b"/"shared", reason).

    Reason is one of "named" (the fact's own words name one side),
    "both" (it names both sides, or carries two subject pronouns —
    genuinely about both, never re-examined by a weaker signal),
    "pronoun" (one comparative pronoun), "source" (the source title/URL
    names one side), or "unattributed" (levels 1–3 all silent — the only
    facts the semantic pass in ``_compare_items`` may re-examine).
    Precedence, strongest signal first:

    1. The fact's own words — full-name containment wins, distinctive
       tokens are the fallback (word-boundary based, so a one-letter
       side ("A") never matches the "a" inside "quantum").
    2. Comparative pronouns — "the former" names side A, "the latter"
       side B, and so do "the first"/"the second" — but only when the
       pointer is USED as one (Run 39): followed by a verb ("The former
       is faster.") or a noun naming the side itself ("The second model
       is safer."), or the object of a comparison ("faster than the
       latter"). Up to two adverbs may sit between pointer and follower
       ("The latter clearly outshines the other." — Run 42). A verb the
       list does not know still counts when the sentence's shape proves
       the pointer is the subject: the word after the pointer takes "the
       other" / "the latter" as its object
       ("The latter outshines the other." — Run 41). A step in a
       sequence ("The first step is to install it.") or a role ("The
       former CEO praised the tool.") is not a pointer at a side, and
       neither is a bare object pointer on its own ("It is cheap, unlike
       the latter." is about "it"). "the first"/"the second"
       additionally need a comparative marker ("than", "faster", "wins",
       ... — Run 38). A gated-out pointer falls through to the source
       level, and then to "unattributed" so the semantic pass may still
       rescue it — and an object pointer is not lost there: the semantic
       pass uses its side as an exclusion (Run 40). A pointer
       immediately preceded by a contrast preceder is the OBJECT even
       when the clause's verb follows it — the verb belongs to the
       earlier subject ("The former rather than the latter wins." is
       side A — Run 45). Only consulted when the fact names neither
       side; two subject pronouns in one fact mean the fact is about
       both sides, so it stays shared — but a subject pointer plus an
       object pointer attributes to the subject's side (Run 45).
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

    # A pointer only counts when it is used as one (Run 39): followed
    # by a verb or a side-naming noun, or the object of a comparison.
    # A subject pointer attributes the fact to its side — even when an
    # object pointer names the other side as well (Run 45): the object
    # pointer only says "compared against", not "about", so "The
    # former is faster than the latter." is a point for A, and "The
    # latter, unlike the former, is faster." is a point for B. Only two
    # SUBJECT pointers mean the fact is about both sides. An object
    # pointer on its own still attributes nothing ("It is cheap,
    # unlike the latter." is about "it", not about side B) — the fact
    # falls through, and the semantic pass uses the object side as an
    # exclusion (see ``_object_pointer_side`` / ``_semantic_side``,
    # Run 40).
    subject_sides, _object_sides = _pointer_sides(text, a, b)
    if len(subject_sides) == 1:
        return subject_sides.pop(), "pronoun"
    if len(subject_sides) > 1:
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


# Semantic side-matching: the fourth and weakest level, for facts
# levels 1–3 could not attribute at all. A fact is compared against each
# side's profile: the mean vector of that side's already-attributed facts.
# The side NAME is deliberately not in the profile — names are level 1's
# job, and the name vector only dilutes the facts (measured in Run 36:
# with the name included, "It is fast and cheap." scores 0.41 vs 0.73
# without it, while the noise floor barely moves). The comparison's own
# frame words ("the first"/"the second"/"the former"/"the latter") are
# excluded the same way (Run 38): they point at a side, they are not
# what the side is about — a profile built from "The first is faster."
# must say "is faster.", or the semantic pass re-attributes every
# "first step ..." fact to side A on that one word.
#
# Two vector sources, in order (Run 37):
#
# 1. API embeddings (``gemini-embedding-001`` via
#    ``memory_store.compute_gemini_embedding``) when the registry has an
#    embedder — production gets one from the settings' Gemini key, tests
#    inject a fake. Dense vectors see meaning, not spelling: "It is
#    inexpensive." matches side A's "cheap", and "It reviews its own
#    output carefully." matches side B's "careful" — both fail the local
#    token guard below, which is why this level exists. The guard is
#    therefore NOT applied on the API path: it would block exactly the
#    synonym/stem wins the API is for, and dense vectors do not suffer
#    the hash collisions the guard was built to catch.
# 2. Local vectors (``memory_store.compute_local_vector`` — the same
#    offline hashed vector recall/dedup already use, no API key, no
#    network) whenever the API path is unavailable or fails — the Run 36
#    behaviour, with its margin + similarity floor + shared-word guard.
#    A fact that passes the vector gates but shares no distinctive word
#    with the winner stays shared: a wrong attribution is worse than a
#    shared bucket. Stem-only evidence ("carefully" vs "careful") does
#    not pass the guard on this path — the API path is the fix for that.
#
# API calibration — measured on the canned compare vocabulary against
# the REAL API (probe, 6 Dec 2026: 13 texts, 3072-dim vectors), not
# guessed. True wins score margin 0.055–0.212 (1-fact profiles) and
# 0.092–0.242 (2-fact profiles); unrelated/shared facts score margin
# <= 0.025 in all 8 samples, both profile sizes. Similarity alone does
# NOT separate them on dense vectors — noise reaches sim 0.71 ("It does
# something." vs a 2-fact side B) while a true win sits at 0.56 ("It
# reviews its own output carefully." vs a 1-fact side A) — so the margin
# gate does the real work and the similarity floor is only a guard
# against degenerate near-zero vectors. The margin threshold sits in the
# measured gap (0.025 noise ceiling, 0.055 thinnest true win — "It
# answers in milliseconds." against a 1-fact profile, 0.015 above the
# bar); with a thin profile such facts stay shared, which is the safe
# direction. Synonym/stem wins measured: "It is inexpensive." margin
# 0.109/0.092 -> A, "It reviews its own output carefully." 0.132/0.242
# -> B. Local thresholds (Run 36) are unchanged — hashed vectors live
# on a different scale and their calibration still holds.
_SEMANTIC_MARGIN = 0.18
_SEMANTIC_MIN_SIM = 0.20
_API_SEMANTIC_MARGIN = 0.04
_API_SEMANTIC_MIN_SIM = 0.50


# Frame words of the comparison itself — "the first"/"the second"/
# "the former"/"the latter" point at a side (level 2's job), they say
# nothing about what the side IS. They are excluded from the semantic
# profiles for the same reason the side NAME is (Run 36): a profile is
# what a side is about, and a pointer is not content. Without this,
# the level-2 gate leaks through the back door: "The first is faster."
# attributed to A by pronoun would put "first" in side A's profile,
# and the semantic pass would then re-attribute "The first step is to
# install it." to A on that one word — measured before this fix:
# local 1-fact profile sim 0.60 / margin 0.31, API 1-fact margin
# 0.061, both past their bars. Scrubbing keeps the content ("is
# faster.") and drops only the pointer.
_FRAME_WORDS = frozenset({"first", "second", "former", "latter"})


def _scrub_frame_words(text: str) -> str:
    """Drop the ordinal/pronoun frame phrases from a profile text, so
    only what the fact says about the side is vectorised."""
    return re.sub(
        r"\bthe\s+(?:first|second|former|latter)\b", " ", text or "", flags=re.IGNORECASE
    ).strip()


# A comparison-object clause: the preceder plus the pointer it points
# at — ", unlike the latter", "than the former", "compared with the
# latter". Same words as ``_POINTER_PRECEDERS`` (the two-word lookback
# in ``_pointer_use_kind`` catches the multi-word forms "compared
# with"/"in contrast to"/"as opposed to" via their head word), written
# out here because the clause also has to be *removed*, not just
# recognised. Run 46: "in place of" / "in lieu of" join them — the
# three-word phrases are written out in full for the same reason.
# Run 47: "in preference to" joins them too — same three-word shape,
# different family (preference, not substitution). Run 48: "in
# favour of" / "in favor of" join them too — same three-word
# shape, preference family, British and American spellings both.
# Run 51: "in comparison to" / "in comparison with" join them too —
# same three-word shape, both prepositions ("to" and "with"). Unlike
# the earlier phrases the scrub did NOT already write this one out:
# before this run "It is cheap, in comparison to the latter." came
# back unchanged and was no object-pointer exclusion either
# (probe-measured), so the entry is load-bearing here, not a pin.
# Run 52: "in contrast with" joins them too — the "with" sibling
# Run 50 never added ("in contrast to" was already written out, so
# the scrub returned "It is cheap, in contrast with the latter."
# unchanged, probe-measured).
_POINTER_CLAUSE_PRECEDER = (
    r"(?:unlike|than|versus|vs\.?|against|beside|compared\s+(?:with|to)"
    r"|in\s+contrast\s+(?:to|with)|as\s+opposed\s+to|in\s+place\s+of|in\s+lieu\s+of|in\s+preference\s+to|in\s+favour\s+of|in\s+favor\s+of|in\s+comparison\s+(?:to|with))"
)
_POINTER_CLAUSE_TRAILING = re.compile(
    r",?\s*" + _POINTER_CLAUSE_PRECEDER + r"\s+the\s+(?:former|latter|first|second)\b[^.,;]*[.,;]?\s*$",
    re.IGNORECASE,
)
_POINTER_CLAUSE_LEADING = re.compile(
    r"^\s*" + _POINTER_CLAUSE_PRECEDER + r"\s+the\s+(?:former|latter|first|second)\b[^.,;]*,?\s*",
    re.IGNORECASE,
)


def _scrub_pointer_clause(text: str) -> str:
    """Drop a comparison-object clause from a fact, so only the claim
    about its subject is vectorised: "It is cheap, unlike the latter."
    -> "It is cheap.", "Unlike the latter, it is cheap." -> "it is
    cheap.". The pointer phrase is frame, not content — leaving it in
    pulls the fact's vector toward the compared-against side (measured
    on the real API, Run 40: "It is cheap, unlike the latter." scores
    0.724/0.748, margin 0.024, and stays shared; scrubbed it scores
    like "It is cheap." and lands on side A). Only a clause at the
    start or the end of the fact is stripped — a mid-sentence clause
    ("It is cheap, unlike the latter, and fast.") stays, failing
    closed. The original text comes back when nothing meaningful would
    remain ("Unlike the latter." on its own), so a degenerate fact
    degrades to the old behaviour instead of an empty query. Frame
    words elsewhere in the fact are deliberately NOT scrubbed here:
    stripping "the first" from "The first step needs more time."
    re-opens the Run 38 leak on named profiles (measured: margin
    0.034 -> 0.053, over the 0.04 bar), so the fact keeps its own
    words and only the object clause goes."""
    out = _POINTER_CLAUSE_LEADING.sub("", text or "")
    out = _POINTER_CLAUSE_TRAILING.sub("", out).strip().rstrip(",").strip()
    if not re.search(r"[a-z0-9]", out or ""):
        return text or ""
    return out


def _mean_vector(vecs: List[List[float]]) -> Optional[List[float]]:
    """Unit-normalised mean of a list of vectors; None when empty, zero,
    or mixed-dimension — no evidence, so the caller must not attribute
    anything (a buggy embedder returning ragged vectors degrades to the
    local path instead of raising inside a plan)."""
    if not vecs:
        return None
    dim = len(vecs[0])
    if any(len(v) != dim for v in vecs):
        return None
    mean = [sum(v[i] for v in vecs) / len(vecs) for i in range(dim)]
    norm = math.sqrt(sum(x * x for x in mean))
    if norm <= 1e-9:
        return None
    return [x / norm for x in mean]


# A side profile needs at least this many distinctive content words
# (len >= 4, frame words excluded — the ``_profile_tokens`` cut) to
# count as evidence (Run 39, measured): a one-word profile is noise,
# not signal, on the API path — "The first step needs more time."
# lands on side A (margin 0.052) and "It is inexpensive." on side B
# (margin 0.131), both past the 0.04 bar. Bare-predicate facts are
# filtered out separately by ``_has_subject`` before this count is
# taken. With no profile the side scores 0.0 and its facts honestly
# stay shared; on the API path the caller falls back to the local
# vectors, which fail closed the same way.
_MIN_PROFILE_TOKENS = 2


def _has_subject(text: str) -> bool:
    """True when a (scrubbed) fact text still has a subject: its first
    word is not a verb. A scrubbed pronoun fact ("The first is faster."
    -> "is faster.", "The latter writes careful code." -> "writes
    careful code.") lost its subject to the scrub — it is a bare
    predicate, frame rather than content, and cannot anchor a profile
    on its own (Run 39, measured on the real API: single-pronoun-fact
    profiles misattribute — leak facts land on side A with margins
    0.041–0.050, and true wins like "It is inexpensive." fail to place
    at all — while profiles anchored on a subject-carrying fact
    behave). A bare predicate may still JOIN a profile anchored
    elsewhere; it just cannot be the whole evidence."""
    words = re.findall(r"[a-z0-9]+", (text or "").lower())
    if not words:
        return False
    return not (_word_stems(words[0]) & _POINTER_VERBS)


def _side_profile(
    fact_texts: List[str], embed_fn: Optional[Callable[[str], Optional[List[float]]]] = None
) -> Optional[List[float]]:
    """Mean vector of a side's attributed facts, unit-normalised; None
    when the side has no attributed facts yet (no evidence, so the
    semantic pass must not attribute anything to it) — or, on the API
    path, when any fact fails to embed, so the caller can fall back to
    the local vectors instead of scoring one side 0.0. Also None when
    the scrubbed facts carry fewer than ``_MIN_PROFILE_TOKENS``
    distinctive words, or when no fact still has a subject after
    scrubbing (every fact is a bare predicate left over from scrubbing
    a pronoun — see ``_has_subject``): one word of evidence, or a
    subject-less predicate, is not a profile (Run 39). A bare predicate
    may still join a profile anchored elsewhere — it just cannot anchor
    one. Frame words are scrubbed first (see ``_scrub_frame_words``):
    the pointer "the first" is not content, and leaving it in would let
    a gated-out ordinal fact match the profile on that word alone."""
    texts = [_scrub_frame_words(t) for t in fact_texts]
    texts = [t for t in texts if (t or "").strip()]
    if not texts:
        return None
    if not any(_has_subject(t) for t in texts):
        return None
    if len(_profile_tokens(texts)) < _MIN_PROFILE_TOKENS:
        return None
    if embed_fn is not None:
        vecs = []
        for text in texts:
            vec = embed_fn(text)
            if vec is None:
                return None
            vecs.append(vec)
        return _mean_vector(vecs)
    return _mean_vector([compute_local_vector(t) for t in texts])


def _profile_tokens(fact_texts: List[str]) -> set:
    """Distinctive words (len >= 4, same cut as ``_side_tokens``) of a
    side's attributed facts — the grounding vocabulary the semantic
    pass must share at least one word with. Frame words ("first",
    "second", "former", "latter") are excluded: they point at a side,
    they are not what the side is about, and counting them would let a
    gated-out ordinal fact pass the guard on that word alone."""
    tokens: set = set()
    for text in fact_texts:
        tokens.update(
            t
            for t in re.split(r"[^a-z0-9]+", (text or "").lower())
            if len(t) >= 4 and t not in _FRAME_WORDS
        )
    return tokens


def _semantic_side(
    fact: str,
    profile_a: Optional[List[float]],
    profile_b: Optional[List[float]],
    tokens_a: set,
    tokens_b: set,
    embed_fn: Optional[Callable[[str], Optional[List[float]]]] = None,
    min_sim: float = _SEMANTIC_MIN_SIM,
    margin: float = _SEMANTIC_MARGIN,
    exclude: str = "",
) -> str:
    """Semantic attribution for an unattributed fact: "a", "b", or
    "shared". Assigns to the nearer profile only when the winner's
    similarity clears ``min_sim`` and beats the loser by at least
    ``margin``. On the local path (``embed_fn`` None) the fact must also
    share at least one distinctive word with the winner's facts — the
    guard against hash-collision similarity. On the API path the guard
    is skipped on purpose (dense vectors have no collisions to guard
    against, and the guard would block the synonym/stem wins the API
    level exists for). A missing profile scores 0.0, so a side with no
    attributed facts can never win; a fact the embedder cannot embed
    stays shared.

    The fact is vectorised with its comparison-object clause scrubbed
    (``_scrub_pointer_clause``): "It is cheap, unlike the latter." is
    scored as "It is cheap.", so the pointer phrase cannot pull the
    vector toward the compared-against side.

    ``exclude`` is the side an object pointer names ("a"/"b", from
    ``_object_pointer_side``): the fact is NOT about that side, so
    that side is out by pointer logic, not by similarity — the other
    side then wins on the similarity floor alone (plus the token guard
    on the local path), with no margin needed, because there is only
    one candidate left. That is what rescues "It is cheap, unlike the
    former." onto side B: the pointer says "not A", so the
    "cheap"-looks-like-A content cannot misattribute it there. With no
    exclusion the margin rule above applies unchanged."""
    query = _scrub_pointer_clause(fact)
    vec = embed_fn(query) if embed_fn is not None else compute_local_vector(query)
    if vec is None:
        return "shared"
    sim_a = cosine_similarity(vec, profile_a) if profile_a else 0.0
    sim_b = cosine_similarity(vec, profile_b) if profile_b else 0.0
    if embed_fn is None:
        query_tokens = {t for t in re.split(r"[^a-z0-9]+", (query or "").lower()) if len(t) >= 4}
    if exclude in ("a", "b"):
        candidate = "b" if exclude == "a" else "a"
        cand_sim = sim_b if candidate == "b" else sim_a
        if cand_sim < min_sim:
            return "shared"
        if embed_fn is None and not query_tokens & (tokens_a if candidate == "a" else tokens_b):
            return "shared"
        return candidate
    winner, winner_sim, loser_sim = ("a", sim_a, sim_b) if sim_a >= sim_b else ("b", sim_b, sim_a)
    if winner_sim < min_sim or winner_sim - loser_sim < margin:
        return "shared"
    if embed_fn is None:
        if not query_tokens & (tokens_a if winner == "a" else tokens_b):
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
        from src.automation.research_helper import web_search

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
        embed_fn: Optional[Callable[[str], Optional[List[float]]]] = None,
    ):
        self.store = store
        self.root = os.path.abspath(workspace_root) if workspace_root else get_workspace_root()
        self.paths = get_workspace_paths(self.root)
        self.search_fn = search_fn or _default_search_fn(settings_getter)
        self.fetch_fn = fetch_fn or _default_fetch_bytes
        self.allow_mutations = bool(allow_mutations)
        # Kept (not just passed to the search default) so the compare
        # semantic pass can build its default API embedder from the same
        # settings — production passes the live settings getter here via
        # UserIntelligenceEngine, so no new wiring was needed in app.py.
        self._settings_getter = settings_getter
        # Explicit embedder wins (tests inject a fake); otherwise the
        # default below reads the Gemini key from settings at compare
        # time, so a key added in Settings takes effect without restart.
        self.embed_fn = embed_fn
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

    def _resolve_embed_fn(self) -> Optional[Callable[[str], Optional[List[float]]]]:
        """The embedder the compare semantic pass should use, if any:
        the explicit override first, else a default built on the
        settings' Gemini key (``compute_gemini_embedding``). The key is
        read fresh on every call and never stored — a missing key means
        the closure returns None per text, so the caller falls back to
        the local vectors. A settings getter that raises never breaks a
        plan either: no embedder, local path. Returns None when there is
        no override and no settings getter at all."""

        if self.embed_fn is not None:
            return self.embed_fn
        getter = self._settings_getter
        if getter is None:
            return None

        def embed(text: str) -> Optional[List[float]]:
            try:
                settings = getter()
            except Exception:
                return None
            key = str(getattr(settings, "api_key", "") or "").strip()
            if not key:
                return None
            return compute_gemini_embedding(text, key)

        return embed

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
        level: a fact none of those could attribute is compared by vector
        against each side's already-attributed facts — API embeddings
        (``gemini-embedding-001``) when the registry has an embedder, so
        synonyms and stems match too ("It is inexpensive." lands on the
        "cheap" side, "carefully" on the "careful" side), falling back to
        the offline local vectors when the API is unavailable or any
        profile fails to embed — so "It is fast and cheap." from a
        neutral source lands on side A because it shares side A's
        vocabulary, while a fact naming both sides, or sharing nothing
        distinctive, honestly stays shared.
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
            # ("both") never reaches this pass. The API path is tried
            # first: one HTTPS call per text (profiles + each
            # unattributed fact), thresholds calibrated on the real API
            # (see the comment above ``_API_SEMANTIC_MARGIN``). If the
            # API fails for a side that HAS facts, the whole pass falls
            # back to the local vectors — never a half-API profile that
            # would score the failed side 0.0 and hand its facts to the
            # other side. A side with no facts legitimately has no
            # profile on either path and scores 0.0, as before. A single
            # fact the API cannot embed stays shared (no evidence for
            # that fact, not a wrong attribution).
            embed_fn = self._resolve_embed_fn()
            profile_a = _side_profile([f["fact"] for f in side_a], embed_fn)
            profile_b = _side_profile([f["fact"] for f in side_b], embed_fn)
            if embed_fn is not None and ((side_a and profile_a is None) or (side_b and profile_b is None)):
                embed_fn = None
                profile_a = _side_profile([f["fact"] for f in side_a])
                profile_b = _side_profile([f["fact"] for f in side_b])
            tokens_a = _profile_tokens([f["fact"] for f in side_a])
            tokens_b = _profile_tokens([f["fact"] for f in side_b])
            for record in unattributed:
                # An object pointer ("unlike the latter") excludes one
                # side: the fact is not about that side, so the other
                # side wins on the similarity floor alone (Run 40).
                side = _semantic_side(
                    record["fact"],
                    profile_a,
                    profile_b,
                    tokens_a,
                    tokens_b,
                    embed_fn=embed_fn,
                    min_sim=_API_SEMANTIC_MIN_SIM if embed_fn is not None else _SEMANTIC_MIN_SIM,
                    margin=_API_SEMANTIC_MARGIN if embed_fn is not None else _SEMANTIC_MARGIN,
                    exclude=_object_pointer_side(record["fact"], a, b),
                )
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
