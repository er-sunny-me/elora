"""Goal -> steps decomposition for the multi-step planner (roadmap #3).

Run 23 gave Elora a planner that runs caller-supplied steps; Run 24 wired
its confidences into the calibration loop. Both still needed a human to
write the steps. This module closes that gap: given a plain goal string it
produces the ordered step descriptors a plan runs on.

Two sources, in order:

1. **Template library** — deterministic, offline, no LLM needed. Common
   goal shapes a PC agent actually gets ("research X", "organise the
   Downloads folder", "summarise this", "write a file", "download Y",
   "compare A and B") map to a fixed, reviewed step sequence. A template match reports
   confidence 0.85: the shape is known, only the topic varies.
2. **LLM decomposition** — only when no template matches. The orchestrator
   is asked (``context_analysis``, ``use_llm=True``) for a JSON array of
   steps; the reply is parsed and validated *strictly* (1-8 steps, unique
   non-empty names, known capabilities) and rejected whole on any defect —
   a half-parsed plan is worse than no plan. A decomposition the LLM
   produced but nobody verified reports confidence 0.6, and the plan
   report carries its source so a caller can see which path was taken.

When neither source works (no template, no LLM available, unparseable
reply) ``decompose`` returns ``ok: False`` with a reason instead of
inventing vacuous steps — a "clarify / execute / verify" filler plan would
run handlers that do not exist and fail later, less honestly.

The descriptors this module returns carry no ``local_fn``: decomposition
is separate from execution binding. ``TaskPlanner.plan_goal`` binds each
step to a handler the caller supplies (by step name, or one default
handler for all steps); a step with no handler fails honestly at run
time with an error naming the step, instead of silently succeeding.
"""
import json
import logging
import re
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

_DEFAULT_CAPABILITY = "context_analysis"
_TEMPLATE_CONFIDENCE = 0.85
_LLM_CONFIDENCE = 0.6
_MAX_STEPS = 8
_MAX_TOPIC_LEN = 200

try:
    from src.intelligence.orchestrator import TASK_PROVIDER_PREFERENCE
except Exception:  # pragma: no cover - import cycle guard; default is safe
    TASK_PROVIDER_PREFERENCE = {_DEFAULT_CAPABILITY: ["local_heuristic"]}


def _topic_from(match: "re.Match[str]", goal: str) -> str:
    """The remainder after the verb phrase, or the whole goal if empty."""
    topic = ""
    if match is not None:
        for group in reversed(match.groups()):
            if group:
                topic = group.strip().strip(" .!?,\"'")
                break
    if not topic:
        topic = goal.strip()
    return topic[:_MAX_TOPIC_LEN]


def _step(name: str, inp: str, capability: str = _DEFAULT_CAPABILITY, required: bool = True) -> Dict[str, Any]:
    return {"name": name, "input": inp, "capability": capability, "required": required}


def _compare_steps(a: str, b: str) -> List[Dict[str, Any]]:
    """The compare shape (Run 34): research both sides, sort the facts by
    side, then present the comparison. Reuses the research shape's first
    two steps — only the last two are compare-specific."""
    a = a[:_MAX_TOPIC_LEN]
    b = b[:_MAX_TOPIC_LEN]
    return [
        _step("gather_sources", f"Find reliable sources comparing: {a} vs {b}"),
        _step("extract_facts", f"Extract the key facts about: {a} vs {b}"),
        _step("compare_items", f"Compare {a} with {b} — sort the gathered facts by side"),
        _step("present_comparison", f"Present the comparison of {a} with {b}"),
    ]


def _compare_sides_from(match: "re.Match[str]") -> Optional[List[Dict[str, Any]]]:
    """Two non-empty sides out of a compare match, or None when the goal
    names only one side ("compare quantum computing") — a one-sided
    compare is underspecified, so it falls through to the LLM path
    instead of running a comparison against nothing."""
    if match is None:
        return None
    groups = [g.strip().strip(" .!?,\"'") for g in match.groups() if g]
    if len(groups) < 2 or not groups[0] or not groups[1]:
        return None
    return _compare_steps(groups[0], groups[1])


# Each template: (pattern, builder). Checked in order — more specific
# shapes first ("write a summary" is a summarise goal, not a write goal).
# Compare needs TWO entries: the "compare ..." verb form is unambiguous
# and goes first, but the bare "A vs B" form must sit AFTER research —
# otherwise "research X vs Y" would parse as sides ("research X", "Y").
_TEMPLATES: List[Any] = [
    (
        re.compile(
            # No "vs" here on purpose: the lazy first group would stop at
            # the "VS" inside "VS Code" ("compare VS Code with Cursor"
            # would parse as sides "V" / "Code with Cursor"). "compare A
            # vs B" is covered by the bare-vs entry below instead.
            r"compare\s+(.+?)\s+(?:with|and|versus)\s+(.+)",
            re.IGNORECASE,
        ),
        lambda m, goal: _compare_sides_from(m),
    ),
    (
        re.compile(
            r"(?:summari[sz]e|brief me on|give me the gist of|tl;dr|(?:write\s+)?a summary of|summary of)\s+(.+)",
            re.IGNORECASE,
        ),
        lambda m, goal: [
            _step("collect_material", f"Collect the material to summarise: {_topic_from(m, goal)}"),
            _step("extract_key_points", f"Extract the key points from: {_topic_from(m, goal)}"),
            _step(
                "present_summary",
                f"Present a short summary of: {_topic_from(m, goal)}",
                required=False,
            ),
        ],
    ),
    (
        re.compile(r"(?:download|fetch|get me|grab)\s+(.+)", re.IGNORECASE),
        lambda m, goal: [
            _step("resolve_source", f"Resolve where to get it from: {_topic_from(m, goal)}"),
            _step("download", f"Download: {_topic_from(m, goal)}"),
            _step("verify_download", f"Verify the download completed and is usable: {_topic_from(m, goal)}"),
        ],
    ),
    (
        re.compile(
            r"(?:write|create|draft|compose)\s+(?:a\s+|an\s+|the\s+)?(.+)",
            re.IGNORECASE,
        ),
        lambda m, goal: [
            _step("outline_content", f"Outline the content for: {_topic_from(m, goal)}"),
            _step("draft_content", f"Draft the content for: {_topic_from(m, goal)}"),
            _step("save_file", f"Save the finished content for: {_topic_from(m, goal)}"),
            _step("verify_file", f"Verify the saved file exists and reads back: {_topic_from(m, goal)}"),
        ],
    ),
    (
        re.compile(
            r"(?:organize|organise|organizing|organising|clean up|tidy|sort(?: out)?)\s+(?:the\s+)?(.+)",
            re.IGNORECASE,
        ),
        lambda m, goal: [
            _step("scan_target", f"Scan what is currently in: {_topic_from(m, goal)}"),
            _step("group_items", f"Decide how to group the items in: {_topic_from(m, goal)}"),
            _step("apply_changes", f"Apply the organisation to: {_topic_from(m, goal)}"),
            _step(
                "verify_result",
                f"Verify the result in: {_topic_from(m, goal)}",
                required=False,
            ),
        ],
    ),
    (
        re.compile(
            r"(?:research(?:ing)?|find out about|learn about|investigat(?:e|ing)|look into|tell me about|what is|what are)\s+(.+)",
            re.IGNORECASE,
        ),
        lambda m, goal: [
            _step("gather_sources", f"Find reliable sources about: {_topic_from(m, goal)}"),
            _step("extract_facts", f"Extract the key facts about: {_topic_from(m, goal)}"),
            _step("write_summary", f"Write a short summary of: {_topic_from(m, goal)}"),
        ],
    ),
    (
        # Bare "A vs B" — after research on purpose (see the header
        # comment): "research X vs Y" must stay a research goal. The
        # optional "compare" prefix is stripped here, so "compare A vs B"
        # (which the verb entry above cannot take — it has no "vs"
        # separator) still parses as sides ("A", "B"), not ("compare A", "B").
        re.compile(
            r"(?:compare\s+)?(.+?)\s+(?:vs\.?|versus)\s+(.+)",
            re.IGNORECASE,
        ),
        lambda m, goal: _compare_sides_from(m),
    ),
]

_DECOMPOSE_PROMPT = (
    "Break this goal into a short ordered plan. Reply with ONLY a JSON array, no other text, "
    "no markdown fences, at most 6 steps. Each step is an object with: "
    '"name" (short snake_case verb phrase), "input" (what the step works on), '
    '"capability" (one of: classification, context_analysis, pattern_analysis, prediction, '
    "deep_analysis), and \"required\" (true/false). "
    "Goal: {goal}"
)


class GoalDecomposer:
    """Turns a goal string into ordered step descriptors for TaskPlanner."""

    def __init__(self, orchestrator=None, skills=None):
        # Imported lazily so unit tests can inject a stub orchestrator.
        if orchestrator is None:
            from src.intelligence.orchestrator import IntelligenceModelOrchestrator

            orchestrator = IntelligenceModelOrchestrator()
        self.orchestrator = orchestrator
        # Optional skill registry (Run 70 — OpenClaw/OpenHands skills): a
        # matched skill is recorded on every decomposition, and its body
        # steers the LLM path. None = no skills (old callers unchanged).
        self.skills = skills
        self.stats: Dict[str, int] = {
            "decompositions": 0,
            "template": 0,
            "llm": 0,
            "failed": 0,
            "skillMatched": 0,
        }

    def get_stats(self) -> Dict[str, int]:
        return dict(self.stats)

    # ---- templates ----

    def _match_template(self, goal: str) -> Optional[List[Dict[str, Any]]]:
        for pattern, builder in _TEMPLATES:
            m = pattern.search(goal)
            if m:
                steps = builder(m, goal)
                if steps is not None:
                    return steps
                # The pattern matched but the builder declined (e.g. a
                # one-sided "compare ...") — keep looking: a later
                # template, or the LLM path, may still fit the goal.
        return None

    # ---- LLM path ----

    @staticmethod
    def _extract_json_array(text: str) -> Any:
        """Parse a JSON array out of an LLM reply, tolerating ```json fences
        and surrounding prose. Returns the parsed value (or raises)."""
        cleaned = text.strip()
        cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned)
        cleaned = re.sub(r"\s*```$", "", cleaned).strip()
        start = cleaned.find("[")
        end = cleaned.rfind("]")
        if start == -1 or end == -1 or end <= start:
            raise ValueError("no JSON array found in decomposition reply")
        return json.loads(cleaned[start : end + 1])

    def _validate_llm_steps(self, raw: Any) -> List[Dict[str, Any]]:
        """Strict validation of LLM-produced steps. Any defect rejects the
        whole decomposition — a half-parsed plan is worse than no plan."""
        if not isinstance(raw, list) or not raw:
            raise ValueError("decomposition must be a non-empty list of steps")
        if len(raw) > _MAX_STEPS:
            raise ValueError(f"decomposition has {len(raw)} steps (max {_MAX_STEPS})")
        steps: List[Dict[str, Any]] = []
        seen = set()
        for i, item in enumerate(raw):
            if not isinstance(item, dict):
                raise ValueError(f"step {i} is not an object")
            name = item.get("name")
            if not isinstance(name, str) or not name.strip():
                raise ValueError(f"step {i} needs a non-empty string 'name'")
            name = name.strip()[:60]
            if name in seen:
                raise ValueError(f"duplicate step name '{name}'")
            seen.add(name)
            inp = item.get("input", "")
            if not isinstance(inp, str):
                raise ValueError(f"step '{name}' 'input' must be a string")
            capability = item.get("capability", _DEFAULT_CAPABILITY)
            if not isinstance(capability, str) or capability not in TASK_PROVIDER_PREFERENCE:
                capability = _DEFAULT_CAPABILITY
            required = item.get("required", True)
            if not isinstance(required, bool):
                raise ValueError(f"step '{name}' 'required' must be a bool")
            steps.append(_step(name, inp[:400], capability, required))
        return steps

    def _decompose_with_llm(self, goal: str, skill: Any = None) -> Dict[str, Any]:
        """Ask the orchestrator for steps. The local fn is only a fallback
        value for when no provider answers: it carries no steps, so the
        caller can tell LLM-unavailable apart from an LLM reply.

        ``skill`` is a matched (Skill, score) pair (Run 70): the skill's
        body is included in the prompt, so the model decomposes the goal
        following the skill's workflow — the moment OpenClaw loads a
        skill's SKILL.md into the agent's context. The body is capped so
        a long skill cannot bloat the prompt.
        """
        prompt = _DECOMPOSE_PROMPT.format(goal=goal)
        if skill is not None:
            body = skill[0].read_body()[:4000]
            prompt += (
                "\n\nFollow this skill's workflow when decomposing the goal "
                f"(skill: {skill[0].name}):\n{body}"
            )
        try:
            sub = self.orchestrator.run_subtask(
                _DEFAULT_CAPABILITY,
                prompt,
                lambda text: {"confidence": 0.2, "steps": []},
                use_llm=True,
                retries=0,
                escalate_below=None,
            )
        except Exception as e:
            logger.warning("decomposer: LLM decomposition raised: %s", e)
            return {"ok": False, "error": f"LLM decomposition failed: {e}"}
        if not sub.get("ok"):
            return {"ok": False, "error": f"LLM decomposition failed: {sub.get('error') or 'subtask failed'}"}
        provider = str(sub.get("provider") or "")
        # Only Mercury/Gemini return {"text": ...} here; Hermes returns its
        # own agent-result shape, which this parser does not understand —
        # treat it as unavailable rather than guessing at its fields.
        if provider not in ("mercury", "gemini"):
            return {
                "ok": False,
                "error": f"LLM decomposition unavailable (provider '{provider}' returned no text)",
            }
        result = sub.get("result") or {}
        text = result.get("text") if isinstance(result, dict) else None
        if not isinstance(text, str) or not text.strip():
            return {"ok": False, "error": "LLM decomposition returned empty text"}
        try:
            steps = self._validate_llm_steps(self._extract_json_array(text))
        except (ValueError, json.JSONDecodeError) as e:
            logger.warning("decomposer: rejecting unparseable LLM steps: %s", e)
            return {"ok": False, "error": f"LLM decomposition was unusable: {e}"}
        return {
            "ok": True,
            "goal": goal,
            "steps": steps,
            "source": "llm",
            "confidence": _LLM_CONFIDENCE,
            "error": None,
        }

    # ---- entry point ----

    def decompose(self, goal: Any) -> Dict[str, Any]:
        """Decompose a goal into step descriptors. Never raises for a bad
        goal — that is an ``ok: False`` result, not an exception.

        A matched skill (Run 70) is recorded on the result as ``"skill"``
        (``{"name", "description", "score"}``) or None. On the template
        path the skill is recorded only — the template is a fixed, reviewed
        step sequence and a skill must not rewrite it. On the LLM path the
        skill's body also steers the decomposition prompt.
        """
        self.stats["decompositions"] += 1
        if not isinstance(goal, str) or not goal.strip():
            self.stats["failed"] += 1
            return {
                "ok": False,
                "goal": goal if isinstance(goal, str) else "",
                "steps": [],
                "source": None,
                "confidence": None,
                "skill": None,
                "error": "goal must be a non-empty string",
            }
        clean = goal.strip()
        skill_hit = self._match_skill(clean)
        steps = self._match_template(clean)
        if steps is not None:
            self.stats["template"] += 1
            return {
                "ok": True,
                "goal": clean,
                "steps": steps,
                "source": "template",
                "confidence": _TEMPLATE_CONFIDENCE,
                "skill": self._skill_summary(skill_hit),
                "error": None,
            }
        out = self._decompose_with_llm(clean, skill=skill_hit)
        if out.get("ok"):
            self.stats["llm"] += 1
        else:
            self.stats["failed"] += 1
            out = dict(out)
            out.setdefault("goal", clean)
            out.setdefault("steps", [])
            out.setdefault("source", None)
            out.setdefault("confidence", None)
        out["skill"] = self._skill_summary(skill_hit)
        return out

    # ---- skills (Run 70) ----

    def _match_skill(self, goal: str) -> Optional[Any]:
        """The registry's best skill for this goal, or None.

        A registry that raises never breaks a decomposition — skills are
        guidance, not a gate — so the failure is logged and the goal
        proceeds without one.
        """
        if self.skills is None:
            return None
        try:
            hit = self.skills.best_match(goal)
        except Exception as e:
            logger.warning("decomposer: skill match failed: %s", e)
            return None
        if hit is not None:
            self.stats["skillMatched"] += 1
        return hit

    @staticmethod
    def _skill_summary(skill_hit: Optional[Any]) -> Optional[Dict[str, Any]]:
        if skill_hit is None:
            return None
        skill, score = skill_hit
        return skill.match_summary(score)
