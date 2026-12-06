"""Evidence-backed Personal User Model (separating long-term knowledge from temporary context)."""
import json
import re
from typing import Any, Dict, List, Optional

from src.intelligence.schema import EPISTEMIC_LEVELS, now_utc_ms, sanitize_intelligence_text


# Do NOT infer sensitive personal attributes (security/privacy requirement)
DISALLOWED_SENSITIVE_TOPICS_RE = re.compile(
    r"\b(medical|diagnosis|religion|political\s+party|caste|ethnicity|sexual\s+orientation|bank\s+balance|aadhaar|pan\s+card)\b",
    re.IGNORECASE,
)

USER_MODEL_SECTIONS = (
    "confirmed_preferences",
    "candidate_preferences",
    "current_projects",
    "repeated_workflows",
    "relevant_habits",
    "historical_corrections",
    "context_dependent_preferences",
)


class PersonalUserModel:
    def __init__(self, store, user_id: str = "local_user"):
        self.store = store
        self.user_id = user_id

    def upsert_entry(
        self,
        section: str,
        model_key: str,
        value: str,
        context_scope: str = "global",
        epistemic_level: str = "inferred_preference",
        confidence: float = 0.55,
        evidence: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        sec = section if section in USER_MODEL_SECTIONS else "candidate_preferences"
        k = sanitize_intelligence_text(model_key, 100).lower()
        v = sanitize_intelligence_text(value, 320)
        scope = sanitize_intelligence_text(context_scope or "global", 100) or "global"
        if not k or not v:
            return {"ok": False, "error": "Key and value required."}
        if DISALLOWED_SENSITIVE_TOPICS_RE.search(f"{k} {v}"):
            return {"ok": False, "blocked": True, "error": "Refusing to infer/store sensitive personal traits."}

        lvl = epistemic_level if epistemic_level in EPISTEMIC_LEVELS else "inferred_preference"
        conf = max(0.05, min(0.99, float(confidence)))
        now = now_utc_ms()

        with self.store._lock, self.store._connect() as conn:
            existing = conn.execute(
                """
                SELECT * FROM user_model_entries
                WHERE user_id=? AND section=? AND model_key=? AND context_scope=?
                """,
                (self.user_id, sec, k, scope),
            ).fetchone()

            if existing:
                ev_list = json.loads(existing["evidence_json"] or "[]")
                if evidence:
                    ev_list.append({**evidence, "ts": now})
                    ev_list = ev_list[-12:]
                same_val = str(existing["value"]).strip().lower() == v.lower()
                new_conf = round(min(0.99, float(existing["confidence"]) + 0.08), 3) if same_val else conf
                new_lvl = lvl
                if same_val and len(ev_list) >= 3 and sec == "candidate_preferences":
                    # Promote repeatedly confirmed candidate preference
                    sec_target = "confirmed_preferences"
                    new_lvl = "confirmed_preference"
                    conn.execute("DELETE FROM user_model_entries WHERE id=?", (existing["id"],))
                    conn.execute(
                        """
                        INSERT INTO user_model_entries(
                            user_id, section, model_key, value, context_scope, epistemic_level,
                            confidence, evidence_json, correction_history_json, status, created_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'active', ?, ?)
                        ON CONFLICT(user_id, section, model_key, context_scope) DO UPDATE SET
                            value=excluded.value, confidence=MAX(confidence, excluded.confidence),
                            epistemic_level=excluded.epistemic_level, evidence_json=excluded.evidence_json,
                            status='active', updated_at=excluded.updated_at
                        """,
                        (
                            self.user_id,
                            sec_target,
                            k,
                            v,
                            scope,
                            new_lvl,
                            max(new_conf, 0.8),
                            json.dumps(ev_list),
                            existing["correction_history_json"],
                            existing["created_at"],
                            now,
                        ),
                    )
                    return {"ok": True, "promoted": True, "section": sec_target, "key": k, "value": v}

                conn.execute(
                    """
                    UPDATE user_model_entries
                    SET value=?, epistemic_level=?, confidence=?, evidence_json=?, status='active', updated_at=?
                    WHERE id=?
                    """,
                    (v, new_lvl, new_conf, json.dumps(ev_list), now, existing["id"]),
                )
                return {"ok": True, "id": int(existing["id"]), "updated": True, "section": sec, "confidence": new_conf}

            ev_init = [{**evidence, "ts": now}] if evidence else []
            cur = conn.execute(
                """
                INSERT INTO user_model_entries(
                    user_id, section, model_key, value, context_scope, epistemic_level,
                    confidence, evidence_json, correction_history_json, status, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, '[]', 'active', ?, ?)
                """,
                (self.user_id, sec, k, v, scope, lvl, conf, json.dumps(ev_init), now, now),
            )
            return {"ok": True, "id": int(cur.lastrowid), "created": True, "section": sec}

    def correct_entry(self, entry_id: int, new_value: str, reason: str = "User correction") -> Dict[str, Any]:
        """Allow user to modify/correct a model entry while preserving historical corrections."""
        v = sanitize_intelligence_text(new_value, 320)
        if not v:
            return {"ok": False, "error": "New value cannot be empty"}
        now = now_utc_ms()
        with self.store._lock, self.store._connect() as conn:
            row = conn.execute(
                "SELECT * FROM user_model_entries WHERE user_id=? AND id=?",
                (self.user_id, int(entry_id)),
            ).fetchone()
            if not row:
                return {"ok": False, "error": f"User model entry #{entry_id} not found"}
            hist = json.loads(row["correction_history_json"] or "[]")
            hist.append(
                {
                    "ts": now,
                    "previousValue": row["value"],
                    "newValue": v,
                    "reason": sanitize_intelligence_text(reason, 200),
                }
            )
            hist = hist[-15:]
            conn.execute(
                """
                UPDATE user_model_entries
                SET value=?, epistemic_level='confirmed_preference', confidence=0.95,
                    correction_history_json=?, updated_at=?
                WHERE id=?
                """,
                (v, json.dumps(hist), now, int(entry_id)),
            )
            # Also log correction explicitly into historical_corrections section
            corr_key = f"correction_{row['model_key']}"
            conn.execute(
                """
                INSERT INTO user_model_entries(
                    user_id, section, model_key, value, context_scope, epistemic_level,
                    confidence, evidence_json, correction_history_json, status, created_at, updated_at
                ) VALUES (?, 'historical_corrections', ?, ?, ?, 'explicit_fact', 0.98, ?, '[]', 'active', ?, ?)
                ON CONFLICT(user_id, section, model_key, context_scope) DO UPDATE SET
                    value=excluded.value, evidence_json=excluded.evidence_json, updated_at=excluded.updated_at
                """,
                (
                    self.user_id,
                    corr_key,
                    f"Changed '{row['value']}' -> '{v}' ({sanitize_intelligence_text(reason, 120)})",
                    row["context_scope"],
                    json.dumps([{"source": "user_correction", "ts": now}]),
                    now,
                    now,
                ),
            )
        return {"ok": True, "id": int(entry_id), "value": v}

    def delete_entry(self, entry_id: int) -> bool:
        with self.store._lock, self.store._connect() as conn:
            cur = conn.execute(
                "DELETE FROM user_model_entries WHERE user_id=? AND id=?",
                (self.user_id, int(entry_id)),
            )
            return cur.rowcount > 0

    def get_full_model(self, active_goals: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Any]:
        with self.store._lock, self.store._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM user_model_entries WHERE user_id=? AND status='active' ORDER BY confidence DESC, updated_at DESC",
                (self.user_id,),
            ).fetchall()

        sections: Dict[str, List[Dict[str, Any]]] = {sec: [] for sec in USER_MODEL_SECTIONS}
        for r in rows:
            sec = r["section"] if r["section"] in sections else "candidate_preferences"
            sections[sec].append(
                {
                    "id": r["id"],
                    "section": sec,
                    "key": r["model_key"],
                    "value": r["value"],
                    "contextScope": r["context_scope"],
                    "epistemicLevel": r["epistemic_level"],
                    "confidence": round(float(r["confidence"]), 3),
                    "evidence": json.loads(r["evidence_json"] or "[]"),
                    "correctionHistory": json.loads(r["correction_history_json"] or "[]"),
                    "updatedAt": r["updated_at"],
                }
            )

        return {
            "sections": sections,
            "activeGoals": active_goals or [],
            "coreProfileFacts": self.store.get_profile(),
            "totalEntries": len(rows),
        }
