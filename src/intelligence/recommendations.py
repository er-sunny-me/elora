"""Advanced Recommendation Intelligence & Controlled Autonomy (L0..L4 safety gating)."""
import json
from typing import Any, Dict, List, Optional

from src.intelligence.schema import AUTONOMY_LEVELS, now_utc_ms, sanitize_intelligence_text


HIGH_RISK_ACTION_TYPES = {"financial", "destructive", "external", "privacy_sensitive", "irreversible", "high"}


class RecommendationAutonomyEngine:
    def __init__(self, store, uncertainty_engine, user_id: str = "local_user"):
        self.store = store
        self.uncertainty = uncertainty_engine
        self.user_id = user_id

    def get_max_autonomy_level(self) -> int:
        with self.store._lock, self.store._connect() as conn:
            row = conn.execute(
                "SELECT value FROM intelligence_controls WHERE key='max_autonomy_level'"
            ).fetchone()
        try:
            lvl = int(row["value"]) if row else 3
            return max(0, min(4, lvl))
        except Exception:
            return 3

    def _category_acceptance_rate(self, category: str) -> float:
        with self.store._lock, self.store._connect() as conn:
            rows = conn.execute(
                "SELECT status FROM recommendations WHERE user_id=? AND category=? AND status IN ('accepted', 'rejected') "
                "ORDER BY resolved_at DESC LIMIT 30",
                (self.user_id, category),
            ).fetchall()
        if not rows:
            return 0.55
        acc = sum(1 for r in rows if r["status"] == "accepted")
        # Laplace-smoothed historical acceptance prior
        return (acc + 1.0) / (len(rows) + 2.0)

    def create_ranked_recommendation(
        self,
        title: str,
        rationale: str,
        category: str = "next_action",
        suggested_action: str = "",
        action_risk: str = "low",
        context_project: str = "",
        goal_id: Optional[int] = None,
        preference_fit: float = 0.65,
        context_relevance: float = 0.7,
        raw_confidence: float = 0.6,
        interruption_cost: float = 0.25,
        evidence: Optional[List[Dict[str, Any]]] = None,
        desired_autonomy_level: int = 3,
    ) -> Dict[str, Any]:
        clean_title = sanitize_intelligence_text(title, 160)
        if not clean_title:
            return {"ok": False, "error": "Title required"}

        now = now_utc_ms()
        # Suppress repetitive recommendations within 12 hours
        cooldown = now - 12 * 3600 * 1000
        with self.store._lock, self.store._connect() as conn:
            dup = conn.execute(
                """
                SELECT id, status FROM recommendations
                WHERE user_id=? AND lower(title)=lower(?) AND (status='pending' OR resolved_at >= ?)
                LIMIT 1
                """,
                (self.user_id, clean_title, cooldown),
            ).fetchone()
            if dup:
                return {"ok": True, "deduplicated": True, "id": int(dup["id"]), "status": dup["status"]}

        cal_conf = self.uncertainty.calibrate_confidence(raw_confidence)
        hist_acc = self._category_acceptance_rate(category)
        goal_bonus = 0.12 if goal_id else 0.0
        cost = max(0.0, min(1.0, float(interruption_cost)))

        score = (
            context_relevance * 0.30
            + preference_fit * 0.22
            + hist_acc * 0.20
            + cal_conf * 0.22
            + goal_bonus
            - (cost * 0.25)
        )
        score = round(max(0.05, min(0.99, score)), 3)

        max_lvl = self.get_max_autonomy_level()
        risk = (action_risk or "low").strip().lower()
        # Predictions never grant permission; high risk actions are always capped at L3 (Recommend only)
        if risk in HIGH_RISK_ACTION_TYPES:
            eff_lvl = min(3, max_lvl, int(desired_autonomy_level))
        else:
            eff_lvl = min(max_lvl, max(0, int(desired_autonomy_level)))

        with self.store._lock, self.store._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO recommendations(
                    user_id, category, title, rationale, suggested_action, action_risk,
                    autonomy_level, context_project, goal_id, score, confidence, interruption_cost,
                    epistemic_level, evidence_json, status, outcome_note, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'prediction', ?, 'pending', '', ?)
                """,
                (
                    self.user_id,
                    sanitize_intelligence_text(category, 60),
                    clean_title,
                    sanitize_intelligence_text(rationale, 360),
                    sanitize_intelligence_text(suggested_action, 240),
                    risk,
                    eff_lvl,
                    sanitize_intelligence_text(context_project, 120),
                    goal_id,
                    score,
                    cal_conf,
                    cost,
                    json.dumps(evidence or []),
                    now,
                ),
            )
            rec_id = int(cur.lastrowid)

        return {
            "ok": True,
            "id": rec_id,
            "score": score,
            "confidence": cal_conf,
            "autonomyLevel": eff_lvl,
            "autonomyLabel": AUTONOMY_LEVELS.get(eff_lvl, "L3: Recommend"),
        }

    def authorize_action(
        self,
        action_name: str,
        action_risk: str = "low",
        prediction_confidence: float = 0.6,
        explicit_user_authorization: bool = False,
    ) -> Dict[str, Any]:
        """Controlled Autonomy gate (L0..L4). Predictions NEVER grant permission on sensitive/destructive actions."""
        max_lvl = self.get_max_autonomy_level()
        risk = (action_risk or "low").strip().lower()

        if explicit_user_authorization:
            return {"authorized": True, "autonomyLevel": 4, "reason": "Explicit user authorization."}

        if risk in HIGH_RISK_ACTION_TYPES or risk == "medium":
            return {
                "authorized": False,
                "requiresConfirmation": True,
                "autonomyLevel": min(3, max_lvl),
                "reason": f"Action risk '{risk}' always requires explicit user approval regardless of prediction confidence.",
            }

        if max_lvl < 4:
            return {
                "authorized": False,
                "requiresConfirmation": True,
                "autonomyLevel": max_lvl,
                "reason": f"Current autonomy cap is {AUTONOMY_LEVELS.get(max_lvl)} (L4 required for auto-execution).",
            }

        if prediction_confidence < 0.78:
            return {
                "authorized": False,
                "requiresConfirmation": True,
                "autonomyLevel": 3,
                "reason": "Confidence below L4 execution threshold (0.78); recommending instead of auto-executing.",
            }

        return {
            "authorized": True,
            "autonomyLevel": 4,
            "reason": f"Low-risk action '{action_name}' authorized under L4 with calibrated confidence {prediction_confidence:.2f}.",
        }

    def record_feedback(self, rec_id: int, accepted: bool, note: str = "") -> Dict[str, Any]:
        now = now_utc_ms()
        status = "accepted" if accepted else "rejected"
        clean_note = sanitize_intelligence_text(note, 240)
        with self.store._lock, self.store._connect() as conn:
            row = conn.execute(
                "SELECT * FROM recommendations WHERE user_id=? AND id=?",
                (self.user_id, int(rec_id)),
            ).fetchone()
            if not row:
                return {"ok": False, "error": f"Recommendation #{rec_id} not found"}
            conn.execute(
                "UPDATE recommendations SET status=?, outcome_note=?, resolved_at=? WHERE id=?",
                (status, clean_note, now, int(rec_id)),
            )

        self.uncertainty.record_prediction_outcome(
            prediction_type=f"recommendation:{row['category']}",
            subject=row["title"],
            predicted_outcome="useful_suggestion",
            stated_confidence=float(row["confidence"]),
            actual_outcome=status,
            was_correct=accepted,
            recommendation_id=int(rec_id),
        )
        return {"ok": True, "id": int(rec_id), "status": status}

    def list_recommendations(self, status: str = "all", limit: int = 20) -> List[Dict[str, Any]]:
        sql = "SELECT * FROM recommendations WHERE user_id=?"
        params: List[Any] = [self.user_id]
        if status and status != "all":
            sql += " AND status=?"
            params.append(status)
        sql += " ORDER BY CASE status WHEN 'pending' THEN 0 ELSE 1 END, score DESC, created_at DESC LIMIT ?"
        params.append(int(limit))
        with self.store._lock, self.store._connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [
            {
                "id": r["id"],
                "category": r["category"],
                "title": r["title"],
                "rationale": r["rationale"],
                "suggestedAction": r["suggested_action"],
                "actionRisk": r["action_risk"],
                "autonomyLevel": r["autonomy_level"],
                "autonomyLabel": AUTONOMY_LEVELS.get(int(r["autonomy_level"]), "L3: Recommend"),
                "contextProject": r["context_project"],
                "goalId": r["goal_id"],
                "score": round(float(r["score"]), 3),
                "confidence": round(float(r["confidence"]), 3),
                "interruptionCost": round(float(r["interruption_cost"]), 3),
                "epistemicLevel": r["epistemic_level"],
                "evidence": json.loads(r["evidence_json"] or "[]"),
                "status": r["status"],
                "outcomeNote": r["outcome_note"],
                "createdAt": r["created_at"],
                "resolvedAt": r["resolved_at"],
            }
            for r in rows
        ]
