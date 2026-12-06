"""Goal & Intent Intelligence (long/short-term goals, milestones, blockers, dependencies, revisions)."""
import json
import re
from typing import Any, Dict, List, Optional

from src.intelligence.knowledge_graph import canonicalize_name
from src.intelligence.schema import now_utc_ms, sanitize_intelligence_text


class GoalIntelligence:
    def __init__(self, store, user_id: str = "local_user"):
        self.store = store
        self.user_id = user_id

    def upsert_goal(
        self,
        title: str,
        horizon: str = "short_term",
        project: str = "",
        description: str = "",
        status: str = "active",
        progress_pct: float = 0.0,
        milestones: Optional[List[str]] = None,
        blockers: Optional[List[str]] = None,
        dependencies: Optional[List[str]] = None,
        epistemic_level: str = "explicit_fact",
        confidence: float = 0.9,
    ) -> Dict[str, Any]:
        clean_title = sanitize_intelligence_text(title, 180)
        if not clean_title:
            return {"ok": False, "error": "Goal title cannot be empty"}
        ctitle = canonicalize_name(clean_title)
        now = now_utc_ms()
        h_clean = horizon if horizon in ("long_term", "short_term", "milestone", "project") else "short_term"
        st = status if status in ("active", "paused", "completed", "archived") else "active"
        pct = max(0.0, min(100.0, float(progress_pct)))

        with self.store._lock, self.store._connect() as conn:
            existing = conn.execute(
                "SELECT * FROM goals WHERE user_id=? AND canonical_title=?",
                (self.user_id, ctitle),
            ).fetchone()

            if existing:
                revs = json.loads(existing["revision_history_json"] or "[]")
                revs.append(
                    {
                        "ts": now,
                        "previousTitle": existing["title"],
                        "previousStatus": existing["status"],
                        "previousProgress": existing["progress_pct"],
                        "note": "Goal revised/updated",
                    }
                )
                revs = revs[-15:]
                new_ms = milestones if milestones is not None else json.loads(existing["milestones_json"] or "[]")
                new_blk = blockers if blockers is not None else json.loads(existing["blockers_json"] or "[]")
                new_dep = dependencies if dependencies is not None else json.loads(existing["dependencies_json"] or "[]")
                comp_at = now if st == "completed" else existing["completed_at"]
                if st == "completed" and pct < 100.0:
                    pct = 100.0
                conn.execute(
                    """
                    UPDATE goals
                    SET title=?, horizon=?, project=?, description=?, status=?, progress_pct=?,
                        milestones_json=?, blockers_json=?, dependencies_json=?, revision_history_json=?,
                        updated_at=?, completed_at=?
                    WHERE id=?
                    """,
                    (
                        clean_title,
                        h_clean,
                        sanitize_intelligence_text(project, 120) or existing["project"],
                        sanitize_intelligence_text(description, 400) or existing["description"],
                        st,
                        pct,
                        json.dumps(new_ms),
                        json.dumps(new_blk),
                        json.dumps(new_dep),
                        json.dumps(revs),
                        now,
                        comp_at,
                        existing["id"],
                    ),
                )
                return {"ok": True, "id": int(existing["id"]), "updated": True, "title": clean_title, "status": st}

            cur = conn.execute(
                """
                INSERT INTO goals(
                    user_id, title, canonical_title, horizon, project, description, status, progress_pct,
                    confidence, epistemic_level, milestones_json, blockers_json, dependencies_json,
                    revision_history_json, created_at, updated_at, completed_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '[]', ?, ?, ?)
                """,
                (
                    self.user_id,
                    clean_title,
                    ctitle,
                    h_clean,
                    sanitize_intelligence_text(project, 120),
                    sanitize_intelligence_text(description, 400),
                    st,
                    100.0 if st == "completed" else pct,
                    max(0.1, min(1.0, float(confidence))),
                    epistemic_level,
                    json.dumps(milestones or []),
                    json.dumps(blockers or []),
                    json.dumps(dependencies or []),
                    now,
                    now,
                    now if st == "completed" else None,
                ),
            )
            return {"ok": True, "id": int(cur.lastrowid), "created": True, "title": clean_title, "status": st}

    def record_progress(
        self,
        goal_id: int,
        note: str,
        delta_pct: float = 10.0,
        source_event: str = "observation",
        new_status: Optional[str] = None,
    ) -> Dict[str, Any]:
        now = now_utc_ms()
        clean_note = sanitize_intelligence_text(note, 300)
        with self.store._lock, self.store._connect() as conn:
            row = conn.execute("SELECT * FROM goals WHERE user_id=? AND id=?", (self.user_id, int(goal_id))).fetchone()
            if not row:
                return {"ok": False, "error": f"Goal #{goal_id} not found"}
            next_pct = max(0.0, min(100.0, float(row["progress_pct"]) + float(delta_pct)))
            st = new_status or ("completed" if next_pct >= 100.0 else row["status"])
            comp_at = now if st == "completed" else row["completed_at"]
            conn.execute(
                "INSERT INTO goal_progress(goal_id, user_id, note, delta_pct, source_event, recorded_at) VALUES (?, ?, ?, ?, ?, ?)",
                (int(goal_id), self.user_id, clean_note or "Progress recorded", float(delta_pct), source_event, now),
            )
            conn.execute(
                "UPDATE goals SET progress_pct=?, status=?, updated_at=?, completed_at=? WHERE id=?",
                (next_pct, st, now, comp_at, int(goal_id)),
            )
        return {"ok": True, "goalId": int(goal_id), "progressPct": next_pct, "status": st}

    def detect_explicit_goal_or_link(self, text: str, project: str = "") -> Dict[str, Any]:
        """Connect interactions to existing goals or capture explicitly stated user goals without inventing intent."""
        clean = sanitize_intelligence_text(text, 400)
        if not clean:
            return {"linkedGoals": [], "capturedGoal": None}
        lower = clean.lower()
        captured = None

        # Only create a goal when user explicitly states one
        m = re.search(
            r"(?:my goal is to|i want to build|i aim to|mera goal hai|target hai|mujhe .* banana hai)\s+(.{6,110})",
            lower,
        )
        if m:
            raw_goal = m.group(1).strip(" .!?,")
            horizon = "long_term" if any(w in lower for w in ("long term", "month", "career", "year", "launch")) else "short_term"
            captured = self.upsert_goal(
                title=raw_goal[:140],
                horizon=horizon,
                project=project,
                description=clean,
                epistemic_level="explicit_fact",
                confidence=0.92,
            )

        linked: List[int] = []
        q_words = {w for w in re.findall(r"\w+", lower) if len(w) >= 3}
        active_goals = self.list_goals(status="active")
        for g in active_goals:
            g_words = {w for w in re.findall(r"\w+", f"{g['title']} {g['project']} {g['description']}".lower()) if len(w) >= 3}
            if project and g["project"] and g["project"].lower() == project.lower():
                match = True
            elif q_words and g_words and len(q_words & g_words) >= 2:
                match = True
            else:
                match = False
            if match:
                self.record_progress(g["id"], f"Related activity: {clean[:140]}", delta_pct=2.0, source_event="interaction_link")
                linked.append(g["id"])

        return {"linkedGoals": linked, "capturedGoal": captured}

    def list_goals(self, status: Optional[str] = None, limit: int = 30) -> List[Dict[str, Any]]:
        sql = "SELECT * FROM goals WHERE user_id=?"
        params: List[Any] = [self.user_id]
        if status and status != "all":
            sql += " AND status=?"
            params.append(status)
        sql += " ORDER BY CASE status WHEN 'active' THEN 0 WHEN 'paused' THEN 1 ELSE 2 END, updated_at DESC LIMIT ?"
        params.append(int(limit))
        with self.store._lock, self.store._connect() as conn:
            rows = conn.execute(sql, params).fetchall()
            out = []
            for r in rows:
                prog = conn.execute(
                    "SELECT note, delta_pct, source_event, recorded_at FROM goal_progress WHERE goal_id=? ORDER BY recorded_at DESC LIMIT 5",
                    (r["id"],),
                ).fetchall()
                out.append(
                    {
                        "id": r["id"],
                        "title": r["title"],
                        "horizon": r["horizon"],
                        "project": r["project"],
                        "description": r["description"],
                        "status": r["status"],
                        "progressPct": round(float(r["progress_pct"]), 1),
                        "confidence": round(float(r["confidence"]), 3),
                        "epistemicLevel": r["epistemic_level"],
                        "milestones": json.loads(r["milestones_json"] or "[]"),
                        "blockers": json.loads(r["blockers_json"] or "[]"),
                        "dependencies": json.loads(r["dependencies_json"] or "[]"),
                        "revisionHistory": json.loads(r["revision_history_json"] or "[]"),
                        "recentProgress": [dict(p) for p in prog],
                        "createdAt": r["created_at"],
                        "updatedAt": r["updated_at"],
                        "completedAt": r["completed_at"],
                    }
                )
        return out

    def delete_goal(self, goal_id: int) -> bool:
        with self.store._lock, self.store._connect() as conn:
            cur = conn.execute("DELETE FROM goals WHERE user_id=? AND id=?", (self.user_id, int(goal_id)))
            return cur.rowcount > 0
