"""Uncertainty Calibration and Causal / Counterfactual Reasoning (correlation vs causation safe)."""
import json
from typing import Any, Dict, List, Optional

from intelligence.schema import EPISTEMIC_LEVELS, now_utc_ms, sanitize_intelligence_text


class ReasoningUncertaintyEngine:
    def __init__(self, store, user_id: str = "local_user"):
        self.store = store
        self.user_id = user_id

    def get_calibration_params(self) -> Dict[str, float]:
        with self.store._lock, self.store._connect() as conn:
            row = conn.execute(
                "SELECT calibration_params_json FROM model_versions WHERE status='active' ORDER BY created_at DESC LIMIT 1"
            ).fetchone()
        if row:
            try:
                p = json.loads(row["calibration_params_json"] or "{}")
                return {"slope": float(p.get("slope", 1.0)), "bias": float(p.get("bias", 0.0))}
            except Exception:
                pass
        return {"slope": 1.0, "bias": 0.0}

    def calibrate_confidence(self, raw_confidence: float) -> float:
        p = self.get_calibration_params()
        raw = max(0.01, min(0.99, float(raw_confidence)))
        adj = (raw * p["slope"]) + p["bias"]
        return round(max(0.05, min(0.98, adj)), 3)

    def assess_claim(
        self,
        raw_confidence: float,
        evidence_count: int = 1,
        epistemic_level: str = "observed_behaviour",
        contradiction_count: int = 0,
    ) -> Dict[str, Any]:
        lvl = epistemic_level if epistemic_level in EPISTEMIC_LEVELS else "hypothesis"
        cal = self.calibrate_confidence(raw_confidence)
        if contradiction_count > 0:
            cal = round(max(0.08, cal - contradiction_count * 0.12), 3)
        insufficient = (evidence_count < 2 and lvl not in ("explicit_fact", "confirmed_preference")) or cal < 0.52
        return {
            "epistemicLevel": lvl,
            "rawConfidence": round(float(raw_confidence), 3),
            "calibratedConfidence": cal,
            "evidenceCount": evidence_count,
            "contradictionCount": contradiction_count,
            "insufficientEvidence": insufficient,
            "caveat": "Insufficient repeated evidence — treat as tentative hypothesis." if insufficient else "",
        }

    def record_prediction_outcome(
        self,
        prediction_type: str,
        subject: str,
        predicted_outcome: str,
        stated_confidence: float,
        actual_outcome: str = "",
        was_correct: Optional[bool] = None,
        recommendation_id: Optional[int] = None,
    ) -> int:
        now = now_utc_ms()
        with self.store._lock, self.store._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO prediction_evaluations(
                    user_id, prediction_type, subject, predicted_outcome, actual_outcome,
                    stated_confidence, was_correct, recommendation_id, evaluated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    self.user_id,
                    sanitize_intelligence_text(prediction_type, 60),
                    sanitize_intelligence_text(subject, 120),
                    sanitize_intelligence_text(predicted_outcome, 240),
                    sanitize_intelligence_text(actual_outcome, 240),
                    max(0.01, min(0.99, float(stated_confidence))),
                    None if was_correct is None else (1 if was_correct else 0),
                    recommendation_id,
                    now,
                ),
            )
            return int(cur.lastrowid)

    def get_calibration_stats(self) -> Dict[str, Any]:
        with self.store._lock, self.store._connect() as conn:
            rows = conn.execute(
                "SELECT stated_confidence, was_correct, prediction_type FROM prediction_evaluations "
                "WHERE user_id=? AND was_correct IS NOT NULL ORDER BY evaluated_at DESC LIMIT 200",
                (self.user_id,),
            ).fetchall()

        if not rows:
            return {
                "evaluatedCount": 0,
                "accuracy": None,
                "brierScore": None,
                "calibrationError": None,
                "driftDetected": False,
            }

        n = len(rows)
        correct = sum(int(r["was_correct"]) for r in rows)
        brier = sum((float(r["stated_confidence"]) - float(r["was_correct"])) ** 2 for r in rows) / n
        mean_conf = sum(float(r["stated_confidence"]) for r in rows) / n
        acc = correct / float(n)
        cal_err = abs(mean_conf - acc)

        # Model drift check: compare recent 15 vs older window
        drift = False
        if n >= 20:
            recent_acc = sum(int(r["was_correct"]) for r in rows[:10]) / 10.0
            older_acc = sum(int(r["was_correct"]) for r in rows[10:]) / float(n - 10)
            drift = (older_acc - recent_acc) > 0.2

        return {
            "evaluatedCount": n,
            "accuracy": round(acc, 3),
            "meanStatedConfidence": round(mean_conf, 3),
            "brierScore": round(brier, 4),
            "calibrationError": round(cal_err, 3),
            "driftDetected": drift,
        }

    def recalibrate_model_version(self) -> Dict[str, Any]:
        """Adjust confidence slope/bias conservatively based on actual evaluated historical outcomes."""
        stats = self.get_calibration_stats()
        if stats["evaluatedCount"] < 5 or stats["accuracy"] is None:
            return {"ok": True, "recalibrated": False, "reason": "Need >=5 evaluated predictions before recalibrating."}
        bias = round(max(-0.2, min(0.2, (stats["accuracy"] - stats["meanStatedConfidence"]) * 0.5)), 4)
        params = {"slope": 1.0, "bias": bias}
        with self.store._lock, self.store._connect() as conn:
            conn.execute(
                "UPDATE model_versions SET calibration_params_json=? WHERE status='active'",
                (json.dumps(params),),
            )
        return {"ok": True, "recalibrated": True, "params": params, "stats": stats}

    # ---- Causal & Counterfactual Reasoning ----
    def propose_causal_hypothesis(
        self,
        phenomenon: str,
        proposed_cause: str,
        counterfactual: str = "",
        competing_causes: Optional[List[str]] = None,
        supporting_evidence: Optional[List[str]] = None,
        contradicting_evidence: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        phen = sanitize_intelligence_text(phenomenon, 180)
        cause = sanitize_intelligence_text(proposed_cause, 200)
        cf = sanitize_intelligence_text(counterfactual, 220)
        sup = [sanitize_intelligence_text(x, 180) for x in (supporting_evidence or []) if x]
        con = [sanitize_intelligence_text(x, 180) for x in (contradicting_evidence or []) if x]
        comp = [sanitize_intelligence_text(x, 160) for x in (competing_causes or []) if x]
        if not phen or not cause:
            return {"ok": False, "error": "Phenomenon and proposed cause are required."}

        # Strictly guard correlation vs causation
        net = max(0, len(sup) - len(con))
        if len(sup) >= 3 and len(con) == 0 and bool(cf):
            nature = "supported_causal_candidate"
            conf = round(min(0.82, 0.48 + net * 0.08), 3)
            status = "supported_candidate"
        else:
            nature = "correlation_only"
            conf = round(max(0.15, min(0.62, 0.28 + net * 0.07 - len(con) * 0.1)), 3)
            status = "tentative"

        now = now_utc_ms()
        with self.store._lock, self.store._connect() as conn:
            existing = conn.execute(
                "SELECT id, supporting_evidence_json, contradicting_evidence_json FROM causal_hypotheses "
                "WHERE user_id=? AND lower(phenomenon)=lower(?) AND lower(proposed_cause)=lower(?)",
                (self.user_id, phen, cause),
            ).fetchone()
            if existing:
                old_sup = json.loads(existing["supporting_evidence_json"] or "[]")
                old_con = json.loads(existing["contradicting_evidence_json"] or "[]")
                merged_sup = list(dict.fromkeys(old_sup + sup))[-15:]
                merged_con = list(dict.fromkeys(old_con + con))[-15:]
                nature2 = "supported_causal_candidate" if (len(merged_sup) >= 3 and len(merged_con) == 0 and cf) else "correlation_only"
                conf2 = round(max(0.15, min(0.85, 0.28 + (len(merged_sup) - len(merged_con)) * 0.08)), 3)
                conn.execute(
                    """
                    UPDATE causal_hypotheses
                    SET counterfactual=?, relationship_nature=?, supporting_evidence_json=?, contradicting_evidence_json=?,
                        competing_causes_json=?, confidence=?, status=?, updated_at=?
                    WHERE id=?
                    """,
                    (
                        cf or "",
                        nature2,
                        json.dumps(merged_sup),
                        json.dumps(merged_con),
                        json.dumps(comp),
                        conf2,
                        "supported_candidate" if nature2 == "supported_causal_candidate" else "tentative",
                        now,
                        existing["id"],
                    ),
                )
                return {"ok": True, "id": int(existing["id"]), "relationshipNature": nature2, "confidence": conf2}

            cur = conn.execute(
                """
                INSERT INTO causal_hypotheses(
                    user_id, phenomenon, proposed_cause, counterfactual, relationship_nature,
                    supporting_evidence_json, contradicting_evidence_json, competing_causes_json,
                    confidence, epistemic_level, status, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'hypothesis', ?, ?, ?)
                """,
                (
                    self.user_id,
                    phen,
                    cause,
                    cf,
                    nature,
                    json.dumps(sup),
                    json.dumps(con),
                    json.dumps(comp),
                    conf,
                    status,
                    now,
                    now,
                ),
            )
            return {"ok": True, "id": int(cur.lastrowid), "relationshipNature": nature, "confidence": conf}

    def list_hypotheses(self, limit: int = 20) -> List[Dict[str, Any]]:
        with self.store._lock, self.store._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM causal_hypotheses WHERE user_id=? ORDER BY confidence DESC, updated_at DESC LIMIT ?",
                (self.user_id, int(limit)),
            ).fetchall()
        return [
            {
                "id": r["id"],
                "phenomenon": r["phenomenon"],
                "proposedCause": r["proposed_cause"],
                "counterfactual": r["counterfactual"],
                "relationshipNature": r["relationship_nature"],
                "supportingEvidence": json.loads(r["supporting_evidence_json"] or "[]"),
                "contradictingEvidence": json.loads(r["contradicting_evidence_json"] or "[]"),
                "competingCauses": json.loads(r["competing_causes_json"] or "[]"),
                "confidence": round(float(r["confidence"]), 3),
                "epistemicLevel": r["epistemic_level"],
                "status": r["status"],
                "updatedAt": r["updated_at"],
            }
            for r in rows
        ]
