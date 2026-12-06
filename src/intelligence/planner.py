"""Multi-step task planning with failure re-planning (roadmap #3).

Plan-and-execute, local-first: a plan is an ordered list of steps; every step
runs through ``IntelligenceModelOrchestrator.run_subtask`` so confidence
escalation and provider fallback come free. When a step fails the planner
re-plans instead of dying:

1. **retry** — re-run the step (bounded, exponential backoff);
2. **substitute** — run a declared alternative step in its place;
3. **skip** — for optional steps, continue with the rest of the plan;
4. **abort** — a required step with no working alternative stops the plan,
   but the results of the steps that already ran are kept, not thrown away.

A later step's ``input`` may be a callable that receives the plan context
(``{step_name: result}`` of the steps that already succeeded), so steps can
build on each other's output. A substituted step's result is stored under
the *original* step's name, so downstream steps never need to know a
substitution happened. A skipped step leaves no context entry.

Uncertainty is used, not ignored: every step records the confidence the
orchestrator reported (``localConfidence`` or the result's own
``confidence``), and the plan summary reports the minimum/mean confidence
and flags the steps below the escalation bar. When the planner is given an
uncertainty engine (the intelligence engine passes its own), each finished
step is also recorded there as a prediction outcome — so the step
confidences finally feed the calibration loop instead of only being
reported.

Goals, not just step lists: ``plan_goal`` decomposes a plain goal string
into steps first (template library, LLM fallback — see
``intelligence/goal_decomposer.py``), then binds each step to a handler
the caller supplies and runs it. Decomposition and execution binding are
deliberately separate: a decomposed step with no handler fails honestly
at run time, naming the step, instead of silently succeeding.
"""
import json
import logging
import time
from collections.abc import Callable as ABCCallable
from typing import Any, Callable, Dict, List, Optional

from src.intelligence.goal_decomposer import GoalDecomposer
from src.intelligence.step_handlers import CONTEXT_MARKER

logger = logging.getLogger(__name__)

_DEFAULT_CAPABILITY = "context_analysis"
_DEFAULT_ESCALATE_BELOW = 0.55


class TaskPlanner:
    """Runs ordered multi-step plans with per-step re-planning on failure."""

    def __init__(self, orchestrator=None, uncertainty=None, decomposer=None, skills=None):
        # Imported lazily so unit tests can inject a stub orchestrator.
        if orchestrator is None:
            from src.intelligence.orchestrator import IntelligenceModelOrchestrator

            orchestrator = IntelligenceModelOrchestrator()
        self.orchestrator = orchestrator
        # Optional calibration sink: anything with record_prediction_outcome
        # (the engine passes its ReasoningUncertaintyEngine). None = the
        # planner reports confidences but records no outcomes.
        self.uncertainty = uncertainty
        # Goal -> steps decomposition (Run 25). A caller may inject its own;
        # by default it shares this planner's orchestrator. A skill registry
        # (Run 70) is passed through so a matched skill is recorded on the
        # plan report and steers the LLM decomposition path.
        self.skills = skills
        self.decomposer = decomposer if decomposer is not None else GoalDecomposer(orchestrator, skills=skills)
        self.stats: Dict[str, int] = {
            "plans": 0,
            "completed": 0,
            "partial": 0,
            "failed": 0,
            "replans": 0,
            "stepsRun": 0,
            "stepsSubstituted": 0,
            "stepsSkipped": 0,
            "outcomesRecorded": 0,
        }
        # Injectable for tests (same pattern as the orchestrator's sleep_fn).
        self.sleep_fn: Callable[[float], None] = time.sleep
        self.backoff_base: float = 0.5

    def get_stats(self) -> Dict[str, int]:
        return dict(self.stats)

    # ---- validation ----

    def _validate_spec(self, spec: Any, where: str) -> Dict[str, Any]:
        if not isinstance(spec, dict):
            raise ValueError(f"{where}: step must be a dict, got {type(spec).__name__}")
        name = spec.get("name")
        if not isinstance(name, str) or not name.strip():
            raise ValueError(f"{where}: step needs a non-empty string 'name'")
        local_fn = spec.get("local_fn")
        if not callable(local_fn):
            raise ValueError(f"{where}: step '{name}' needs a callable 'local_fn'")
        capability = spec.get("capability", _DEFAULT_CAPABILITY)
        if not isinstance(capability, str) or not capability.strip():
            raise ValueError(f"{where}: step '{name}' needs a non-empty string 'capability'")
        inp = spec.get("input", "")
        if not isinstance(inp, (str, ABCCallable)):
            raise ValueError(f"{where}: step '{name}' 'input' must be a string or a callable(context) -> str")
        retries = spec.get("retries", 1)
        if not isinstance(retries, int) or isinstance(retries, bool) or retries < 0:
            raise ValueError(f"{where}: step '{name}' 'retries' must be an int >= 0")
        if "required" in spec and not isinstance(spec["required"], bool):
            raise ValueError(f"{where}: step '{name}' 'required' must be a bool")
        alternatives = spec.get("alternatives", [])
        if not isinstance(alternatives, list):
            raise ValueError(f"{where}: step '{name}' 'alternatives' must be a list of step specs")
        for alt in alternatives:
            if isinstance(alt, dict) and alt.get("alternatives"):
                raise ValueError(
                    f"{where}: step '{name}' alternative '{alt.get('name')}' cannot have its own "
                    "alternatives (one level of substitution only)"
                )
            self._validate_spec(alt, f"{where} -> alternative of '{name}'")
        escalate = spec.get("escalate_below", None)
        if escalate is not None and not isinstance(escalate, (int, float)):
            raise ValueError(f"{where}: step '{name}' 'escalate_below' must be a number or None")
        return spec

    def _validate_plan(self, goal: Any, steps: Any) -> List[Dict[str, Any]]:
        if not isinstance(goal, str) or not goal.strip():
            raise ValueError("run_plan: 'goal' must be a non-empty string")
        if not isinstance(steps, list) or not steps:
            raise ValueError("run_plan: 'steps' must be a non-empty list of step specs")
        seen = set()
        for i, spec in enumerate(steps):
            self._validate_spec(spec, f"step {i}")
            name = spec["name"]
            if name in seen:
                raise ValueError(f"run_plan: duplicate step name '{name}'")
            seen.add(name)
        return steps

    # ---- execution ----

    @staticmethod
    def _emit_progress(
        callback: Optional[Callable[[Dict[str, Any]], None]], event: Dict[str, Any]
    ) -> None:
        """One live-progress event to the callback, or nothing.

        (Run 31.) The callback is a side channel for the dashboard — a
        raising or slow callback must never break the plan, so any
        exception is logged and swallowed here.
        """
        if callback is None:
            return
        try:
            callback(event)
        except Exception as e:
            logger.warning("planner: progress callback failed: %s", e)

    @staticmethod
    def _step_event(
        kind: str, record: Dict[str, Any], index: int, total: int
    ) -> Dict[str, Any]:
        """The ``step_finished`` event for a resolved step record.

        (Run 32.) Carries the step's ``latencyMs`` — the same number the
        finished report stores — so the live panel can show how long each
        step took without waiting for the plan to finish. A step that
        never ran reports ``0.0`` (it took no time at all).
        """
        return {
            "event": kind,
            "step": record["name"],
            "index": index,
            "total": total,
            "status": record["status"],
            "attempts": record.get("attempts", 0),
            "confidence": record.get("confidence"),
            "latencyMs": record.get("latencyMs"),
            "error": record.get("error"),
            "usedAlternative": record.get("usedAlternative"),
        }

    @staticmethod
    def _step_confidence(sub_result: Dict[str, Any]) -> Optional[float]:
        conf = sub_result.get("localConfidence")
        if not isinstance(conf, (int, float)):
            res = sub_result.get("result")
            if isinstance(res, dict):
                conf = res.get("confidence")
        if isinstance(conf, (int, float)):
            return max(0.0, min(1.0, float(conf)))
        return None

    def _attempt_step(
        self, spec: Dict[str, Any], context: Dict[str, Any], step_name: str, replans: List[Dict[str, Any]]
    ) -> Dict[str, Any]:
        """One step spec, with its own retry loop. Returns a step record.

        Never raises: every failure mode is reported in the record, so the
        caller can decide whether to substitute, skip or abort.
        """
        name = spec["name"]
        t0 = time.perf_counter()
        attempts = 0
        last_error: Optional[str] = None
        provider: Optional[str] = None
        confidence: Optional[float] = None
        result: Any = None
        max_attempts = int(spec.get("retries", 1)) + 1

        for attempt in range(1, max_attempts + 1):
            attempts = attempt
            try:
                raw_input = spec.get("input", "")
                input_text = raw_input(context) if callable(raw_input) else str(raw_input)
            except Exception as e:
                last_error = f"input callable failed: {e}"
                logger.warning("planner: step '%s' input failed: %s", name, e)
                break
            try:
                sub = self.orchestrator.run_subtask(
                    spec.get("capability", _DEFAULT_CAPABILITY),
                    input_text,
                    spec["local_fn"],
                    use_llm=bool(spec.get("use_llm", False)),
                    retries=0,  # the planner owns retries; the orchestrator must not double them
                    # Omitted bar = the orchestrator default (0.55); an explicit None
                    # disables confidence escalation for this step.
                    escalate_below=spec.get("escalate_below", _DEFAULT_ESCALATE_BELOW),
                    backoff_base=self.backoff_base,
                )
            except Exception as e:
                sub = {"ok": False, "error": f"orchestrator raised: {e}", "provider": None}
                logger.warning("planner: step '%s' orchestrator raised: %s", name, e)
            provider = sub.get("provider")
            if sub.get("ok"):
                result = sub.get("result")
                confidence = self._step_confidence(sub)
                return {
                    "name": name,
                    "status": "ok",
                    "attempts": attempts,
                    "provider": provider,
                    "confidence": confidence,
                    "escalateBelow": spec.get("escalate_below", _DEFAULT_ESCALATE_BELOW),
                    "latencyMs": round((time.perf_counter() - t0) * 1000, 2),
                    "error": None,
                    "usedAlternative": None,
                    "result": result,
                }
            last_error = str(sub.get("error") or "subtask failed")
            if attempt < max_attempts:
                replans.append(
                    {"step": step_name, "action": "retry", "attempt": attempt, "error": last_error[:300]}
                )
                self.stats["replans"] += 1
                logger.warning(
                    "planner: step '%s' failed (attempt %d/%d: %s) — retrying",
                    name,
                    attempt,
                    max_attempts,
                    last_error,
                )
                self.sleep_fn(self.backoff_base * (2 ** (attempt - 1)))
        return {
            "name": name,
            "status": "failed",
            "attempts": attempts,
            "provider": provider,
            "confidence": confidence,
            "escalateBelow": spec.get("escalate_below", _DEFAULT_ESCALATE_BELOW),
            "latencyMs": round((time.perf_counter() - t0) * 1000, 2),
            "error": last_error,
            "usedAlternative": None,
            "result": None,
        }

    def _record_step_outcomes(self, step_records: List[Dict[str, Any]]) -> None:
        """Feed each finished step into the calibration loop as one
        prediction: "this step will complete, with this confidence".
        A step that ran and produced its result (directly, or via a
        substitution) counts as correct; a step that failed or was skipped
        counts as incorrect. Steps that never ran (``not_run``) have no
        observed outcome and are not recorded.

        The stated confidence is the confidence the step reported — except
        a failed step reports none (its local fn raised, so nothing was
        ever stated). Recording only successes would censor the failures
        out of the calibration stats and make the planner look perfectly
        calibrated by construction, so a step with no stated confidence is
        recorded at its own escalation bar instead: dispatching a step
        assumes it will clear its bar, so the bar is the confidence the
        plan implicitly predicted. That is a documented convention, not a
        measured value. A step that explicitly opted out of escalation
        (``escalate_below=None``) has no bar either and is skipped.
        A broken recorder must never fail a plan, so every call is guarded.
        """
        if self.uncertainty is None:
            return
        for record in step_records:
            status = record.get("status")
            if status in ("not_run", None):
                continue
            confidence = record.get("confidence")
            if confidence is None:
                confidence = record.get("escalateBelow")
            if confidence is None:
                continue
            try:
                self.uncertainty.record_prediction_outcome(
                    prediction_type="planner_step",
                    subject=str(record["name"]),
                    predicted_outcome="step completes",
                    stated_confidence=float(confidence),
                    actual_outcome=str(status),
                    was_correct=status in ("ok", "substituted"),
                )
                self.stats["outcomesRecorded"] += 1
            except Exception as e:
                logger.warning(
                    "planner: could not record calibration outcome for step '%s': %s",
                    record.get("name"),
                    e,
                )

    def plan_goal(
        self,
        goal: str,
        handlers: Optional[Dict[str, Callable[[str], Dict[str, Any]]]] = None,
        default_handler: Optional[Callable[[str, str], Dict[str, Any]]] = None,
        on_step_progress: Optional[Callable[[Dict[str, Any]], None]] = None,
    ) -> Dict[str, Any]:
        """Decompose a goal string into steps, bind handlers, run the plan.

        ``handlers`` maps step name -> ``local_fn(text)``; ``default_handler``
        is ``(step_name, text) -> result`` and covers every step without a
        named handler. A step with neither fails honestly at run time: its
        local fn raises naming the step, so the planner's normal re-planning
        (retry / substitute / skip / abort) applies instead of a silent pass.

        ``on_step_progress`` (Run 31) is passed through to :meth:`run_plan`
        — one live event per step transition, for the dashboard. A
        decomposition failure emits no progress events: there are no steps
        to show yet.

        Returns the usual ``run_plan`` report plus a ``"decomposition"``
        key (``source``/``confidence``). A goal that cannot be decomposed
        returns a failed report with no steps run — decomposition failure
        is a plan outcome, not an exception. Only a malformed ``handlers``
        mapping raises ValueError, before anything runs.
        """
        t0 = time.perf_counter()
        if handlers is not None:
            if not isinstance(handlers, dict):
                raise ValueError("plan_goal: 'handlers' must be a dict of step name -> callable")
            for name, fn in handlers.items():
                if not callable(fn):
                    raise ValueError(f"plan_goal: handler for step '{name}' is not callable")
        if default_handler is not None and not callable(default_handler):
            raise ValueError("plan_goal: 'default_handler' must be callable")

        decomposition = self.decomposer.decompose(goal)
        if not decomposition.get("ok"):
            return {
                "ok": False,
                "status": "failed",
                "plan": goal if isinstance(goal, str) else "",
                "steps": [],
                "results": {},
                "context": {},
                "replans": [],
                "minConfidence": None,
                "meanConfidence": None,
                "lowConfidenceSteps": [],
                "latencyMs": round((time.perf_counter() - t0) * 1000, 2),
                "error": decomposition.get("error") or "goal could not be decomposed into steps",
                "decomposition": {
                    "source": decomposition.get("source"),
                    "confidence": decomposition.get("confidence"),
                },
                # Run 70: the matched skill rides alongside the
                # decomposition, not inside it — the decomposition dict's
                # shape is pinned by tests.
                "skill": decomposition.get("skill"),
            }

        handlers = handlers or {}
        specs: List[Dict[str, Any]] = []
        for desc in decomposition["steps"]:
            name = desc["name"]
            if name in handlers:
                local_fn = handlers[name]
            elif default_handler is not None:
                local_fn = self._bind_default_handler(default_handler, name)
            else:
                local_fn = self._missing_handler_fn(name)
            spec = dict(desc)
            spec["local_fn"] = local_fn
            # Thread earlier results into this step's input: a step can
            # build on what already ran (see _input_with_context). The
            # first step has no prior results and gets its plain input.
            spec["input"] = self._input_with_context(desc.get("input", ""))
            specs.append(spec)

        report = self.run_plan(decomposition["goal"], specs, on_step_progress=on_step_progress)
        report["decomposition"] = {
            "source": decomposition.get("source"),
            "confidence": decomposition.get("confidence"),
        }
        # Run 70: the matched skill rides alongside the decomposition, not
        # inside it — the decomposition dict's shape is pinned by tests.
        report["skill"] = decomposition.get("skill")
        return report

    @staticmethod
    def _input_with_context(base_text: Any) -> Callable[[Dict[str, Any]], str]:
        """Wrap a step's input so later steps see earlier results.

        The planner's context (``{step_name: result}``) is appended under
        the ``CONTEXT_MARKER`` as JSON, capped so a long plan cannot bloat
        a step's prompt. Handlers in ``intelligence/step_handlers.py``
        parse that block; a step with no prior results gets its plain
        input unchanged. The input stays a callable, which
        ``_attempt_step`` already supports.
        """

        def _with_context(context: Dict[str, Any]) -> str:
            if not context:
                return str(base_text)
            try:
                prior = json.dumps(context, default=str)[:4000]
            except Exception:
                prior = "{}"
            return f"{base_text}\n\n{CONTEXT_MARKER}\n{prior}"

        return _with_context

    @staticmethod
    def _bind_default_handler(
        default_handler: Callable[[str, str], Dict[str, Any]], step_name: str
    ) -> Callable[[str], Dict[str, Any]]:
        def fn(text: str) -> Dict[str, Any]:
            return default_handler(step_name, text)

        return fn

    @staticmethod
    def _missing_handler_fn(step_name: str) -> Callable[[str], Dict[str, Any]]:
        def fn(text: str) -> Dict[str, Any]:
            raise RuntimeError(
                f"no handler registered for step '{step_name}' — "
                "pass handlers={'" + step_name + "': fn} or a default_handler to plan_goal"
            )

        return fn

    def run_plan(
        self,
        goal: str,
        steps: List[Dict[str, Any]],
        on_step_progress: Optional[Callable[[Dict[str, Any]], None]] = None,
    ) -> Dict[str, Any]:
        """Run a multi-step plan. Returns a full plan report (never raises
        for step failures — those are plan outcomes; only a malformed plan
        raises ValueError, before anything runs).

        ``on_step_progress`` (Run 31) is an optional side-channel callback
        for live progress: it receives one small JSON-safe dict per event
        (``plan_started`` once, then ``step_started`` / ``step_finished``
        per step, and ``step_finished`` with status ``"not_run"`` for the
        steps an abort never reached). Each ``step_finished`` also carries
        the step's ``latencyMs`` (Run 32 — the same number the finished
        report stores; ``0.0`` for a step that never ran), so the live
        panel can show per-step time without waiting for the plan to
        finish. Each ``step_started`` carries ``startedAtMs`` (Run 33 —
        wall-clock epoch ms when the attempt began), so the panel can
        show the running step's live elapsed time; an alternative attempt
        re-starts the clock. The report itself is unchanged — progress is
        a live view, not a second result. A callback that raises is logged
        and ignored; it can never break the plan.
        """
        steps = self._validate_plan(goal, steps)
        t0 = time.perf_counter()
        self.stats["plans"] += 1
        self._emit_progress(
            on_step_progress,
            {"event": "plan_started", "goal": goal, "steps": [s["name"] for s in steps], "total": len(steps)},
        )

        context: Dict[str, Any] = {}
        results: Dict[str, Any] = {}
        step_records: List[Dict[str, Any]] = []
        replans: List[Dict[str, Any]] = []
        status = "completed"
        error: Optional[str] = None

        for i, spec in enumerate(steps):
            name = spec["name"]
            self.stats["stepsRun"] += 1
            self._emit_progress(
                on_step_progress,
                {
                    "event": "step_started",
                    "step": name,
                    "index": i,
                    "total": len(steps),
                    # Run 33: wall-clock start, so the panel can show the
                    # running step's live elapsed time.
                    "startedAtMs": int(time.time() * 1000),
                },
            )
            record = self._attempt_step(spec, context, name, replans)

            if record["status"] == "ok":
                record["usedAlternative"] = None
                step_records.append(record)
                results[name] = record["result"]
                context[name] = record["result"]
                self._emit_progress(on_step_progress, self._step_event("step_finished", record, i, len(steps)))
                continue

            # Step failed after its retries: re-plan.
            substituted = False
            for alt in spec.get("alternatives", []):
                self._emit_progress(
                    on_step_progress,
                    {
                        "event": "step_started",
                        "step": name,
                        "index": i,
                        "total": len(steps),
                        "alternative": alt["name"],
                        # Run 33: a substitute attempt re-starts the
                        # clock — the elapsed time is for this attempt.
                        "startedAtMs": int(time.time() * 1000),
                    },
                )
                alt_record = self._attempt_step(alt, context, name, replans)
                if alt_record["status"] == "ok":
                    replans.append(
                        {
                            "step": name,
                            "action": "substitute",
                            "attempt": alt_record["attempts"],
                            "detail": f"primary failed ({(record['error'] or '')[:200]}); "
                            f"alternative '{alt['name']}' succeeded",
                        }
                    )
                    self.stats["replans"] += 1
                    self.stats["stepsSubstituted"] += 1
                    record = dict(alt_record)
                    record["name"] = name  # result lives under the original step name
                    record["status"] = "substituted"
                    record["usedAlternative"] = alt["name"]
                    step_records.append(record)
                    results[name] = record["result"]
                    context[name] = record["result"]
                    substituted = True
                    status = "partial"
                    break
                replans.append(
                    {
                        "step": name,
                        "action": "substitute_failed",
                        "attempt": alt_record["attempts"],
                        "detail": f"alternative '{alt['name']}' also failed: "
                        f"{(alt_record['error'] or '')[:200]}",
                    }
                )
                self.stats["replans"] += 1
            if substituted:
                self._emit_progress(on_step_progress, self._step_event("step_finished", record, i, len(steps)))
                continue

            if not spec.get("required", True):
                replans.append(
                    {
                        "step": name,
                        "action": "skip",
                        "attempt": record["attempts"],
                        "detail": f"optional step failed ({(record['error'] or '')[:200]}); continuing",
                    }
                )
                self.stats["replans"] += 1
                self.stats["stepsSkipped"] += 1
                record["status"] = "skipped"
                step_records.append(record)
                results[name] = None
                status = "partial"
                self._emit_progress(on_step_progress, self._step_event("step_finished", record, i, len(steps)))
                continue

            # Required step, no working alternative: abort the rest of the plan.
            replans.append(
                {
                    "step": name,
                    "action": "abort",
                    "attempt": record["attempts"],
                    "detail": f"required step failed ({(record['error'] or '')[:200]}); "
                    "remaining steps not run",
                }
            )
            self.stats["replans"] += 1
            error = record["error"]
            step_records.append(record)
            results[name] = None
            status = "failed"
            self._emit_progress(on_step_progress, self._step_event("step_finished", record, i, len(steps)))
            break

        # Steps after an abort never ran — record them so the report is complete.
        if status == "failed":
            ran_names = {r["name"] for r in step_records}
            for j, spec in enumerate(steps):
                if spec["name"] not in ran_names:
                    # (Run 32.) The live event goes through the same
                    # `_step_event` as every other finish, so a `not_run`
                    # step carries the same shape — including `latencyMs`
                    # 0.0 — instead of a hand-built second shape that can
                    # drift from it.
                    record = {
                        "name": spec["name"],
                        "status": "not_run",
                        "attempts": 0,
                        "provider": None,
                        "confidence": None,
                        "escalateBelow": spec.get("escalate_below", _DEFAULT_ESCALATE_BELOW),
                        "latencyMs": 0.0,
                        "error": None,
                        "usedAlternative": None,
                        "result": None,
                    }
                    step_records.append(record)
                    results[spec["name"]] = None
                    # Live progress: the step never started, but the panel
                    # should show it as not run, not stuck "pending".
                    self._emit_progress(
                        on_step_progress, self._step_event("step_finished", record, j, len(steps))
                    )

        confidences = [r["confidence"] for r in step_records if r["confidence"] is not None]
        # Low = below that step's own escalation bar (None bar = no escalation,
        # so the step can never be low-confidence).
        low = [
            r["name"]
            for r in step_records
            if r["confidence"] is not None
            and r.get("escalateBelow") is not None
            and r["confidence"] < r["escalateBelow"]
        ]
        self.stats[status] += 1
        self._record_step_outcomes(step_records)
        return {
            "ok": status != "failed",
            "status": status,
            "plan": goal,
            "steps": step_records,
            "results": results,
            "context": context,
            "replans": replans,
            "minConfidence": min(confidences) if confidences else None,
            "meanConfidence": round(sum(confidences) / len(confidences), 3) if confidences else None,
            "lowConfidenceSteps": low,
            "latencyMs": round((time.perf_counter() - t0) * 1000, 2),
            "error": error,
        }
