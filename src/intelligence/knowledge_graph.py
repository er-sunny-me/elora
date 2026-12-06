"""Personal Knowledge Graph with context-aware retrieval, evidence provenance, and contradiction handling."""
import json
import re
from typing import Any, Dict, List, Optional, Tuple

from src.intelligence.schema import now_utc_ms, sanitize_intelligence_text


OPPOSING_RELATIONS = {
    "PREFERS_FOR": "AVOIDS_FOR",
    "AVOIDS_FOR": "PREFERS_FOR",
    "LIKES": "DISLIKES",
    "DISLIKES": "LIKES",
}


def canonicalize_name(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", (name or "").strip().lower()).strip("_") or "unnamed"


class PersonalKnowledgeGraph:
    def __init__(self, store, user_id: str = "local_user"):
        self.store = store
        self.user_id = user_id

    def upsert_entity(
        self,
        entity_type: str,
        name: str,
        description: str = "",
        confidence: float = 0.65,
        epistemic_level: str = "observed_behaviour",
        source_memory_id: Optional[int] = None,
        evidence: Optional[Dict[str, Any]] = None,
        attributes: Optional[Dict[str, Any]] = None,
    ) -> int:
        clean_name = sanitize_intelligence_text(name, 140)
        if not clean_name:
            raise ValueError("Entity name cannot be empty")
        etype = (entity_type or "concept").strip().lower()
        cname = canonicalize_name(clean_name)
        now = now_utc_ms()
        conf = max(0.05, min(0.99, float(confidence)))

        with self.store._lock, self.store._connect() as conn:
            row = conn.execute(
                "SELECT id, confidence, evidence_json, attributes_json, description, epistemic_level FROM kg_entities "
                "WHERE user_id=? AND entity_type=? AND canonical_name=?",
                (self.user_id, etype, cname),
            ).fetchone()
            if row:
                ev_list = json.loads(row["evidence_json"] or "[]")
                if evidence:
                    ev_list.append({**evidence, "ts": now})
                    ev_list = ev_list[-12:]
                attrs = json.loads(row["attributes_json"] or "{}")
                if attributes:
                    attrs.update(attributes)
                new_conf = round(max(float(row["confidence"]), conf), 4)
                new_desc = sanitize_intelligence_text(description, 320) or row["description"]
                new_ep = epistemic_level if epistemic_level == "explicit_fact" else row["epistemic_level"]
                conn.execute(
                    """
                    UPDATE kg_entities
                    SET description=?, confidence=?, epistemic_level=?, evidence_json=?, attributes_json=?,
                        source_memory_id=COALESCE(?, source_memory_id), status='active', updated_at=?
                    WHERE id=?
                    """,
                    (
                        new_desc,
                        new_conf,
                        new_ep,
                        json.dumps(ev_list),
                        json.dumps(attrs),
                        source_memory_id,
                        now,
                        row["id"],
                    ),
                )
                return int(row["id"])

            ev_init = [{**evidence, "ts": now}] if evidence else []
            cur = conn.execute(
                """
                INSERT INTO kg_entities(
                    user_id, entity_type, name, canonical_name, description, confidence,
                    epistemic_level, source_memory_id, evidence_json, attributes_json, status, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'active', ?, ?)
                """,
                (
                    self.user_id,
                    etype,
                    clean_name,
                    cname,
                    sanitize_intelligence_text(description, 320),
                    conf,
                    epistemic_level,
                    source_memory_id,
                    json.dumps(ev_init),
                    json.dumps(attributes or {}),
                    now,
                    now,
                ),
            )
            return int(cur.lastrowid)

    def add_relationship(
        self,
        source_type: str,
        source_name: str,
        relation_type: str,
        target_type: str,
        target_name: str,
        context_scope: str = "global",
        confidence: float = 0.65,
        epistemic_level: str = "observed_behaviour",
        evidence: Optional[Dict[str, Any]] = None,
        source_memory_id: Optional[int] = None,
        exclusive_in_scope: bool = False,
    ) -> Dict[str, Any]:
        src_id = self.upsert_entity(
            source_type,
            source_name,
            confidence=confidence,
            epistemic_level=epistemic_level,
            source_memory_id=source_memory_id,
            evidence=evidence,
        )
        tgt_id = self.upsert_entity(
            target_type,
            target_name,
            confidence=confidence,
            epistemic_level=epistemic_level,
            source_memory_id=source_memory_id,
            evidence=evidence,
        )
        rel = re.sub(r"[^A-Z0-9_]+", "_", (relation_type or "RELATES_TO").strip().upper())
        scope = sanitize_intelligence_text(context_scope or "global", 120) or "global"
        now = now_utc_ms()
        conf = max(0.05, min(0.99, float(confidence)))

        with self.store._lock, self.store._connect() as conn:
            existing = conn.execute(
                """
                SELECT * FROM kg_relationships
                WHERE user_id=? AND source_entity_id=? AND relation_type=? AND target_entity_id=?
                  AND context_scope=? AND status='active'
                """,
                (self.user_id, src_id, rel, tgt_id, scope),
            ).fetchone()

            if existing:
                ev_list = json.loads(existing["evidence_json"] or "[]")
                if evidence:
                    ev_list.append({**evidence, "ts": now})
                    ev_list = ev_list[-16:]
                old_c = float(existing["confidence"])
                boosted = round(min(0.99, max(old_c, conf) + 0.04), 4)
                new_ep = "confirmed_preference" if len(ev_list) >= 3 and existing["epistemic_level"] == "inferred_preference" else existing["epistemic_level"]
                if epistemic_level in ("explicit_fact", "confirmed_preference"):
                    new_ep = epistemic_level
                conn.execute(
                    """
                    UPDATE kg_relationships
                    SET confidence=?, epistemic_level=?, evidence_json=?, version=version+1, updated_at=?
                    WHERE id=?
                    """,
                    (boosted, new_ep, json.dumps(ev_list), now, existing["id"]),
                )
                conn.execute(
                    """
                    INSERT INTO kg_relationship_history(
                        relationship_id, user_id, action, previous_confidence, new_confidence,
                        previous_status, new_status, reason, recorded_at
                    ) VALUES (?, ?, 'reinforced', ?, ?, 'active', 'active', ?, ?)
                    """,
                    (
                        existing["id"],
                        self.user_id,
                        old_c,
                        boosted,
                        sanitize_intelligence_text((evidence or {}).get("note", "Repeated supporting evidence"), 240),
                        now,
                    ),
                )
                return {"ok": True, "id": int(existing["id"]), "reinforced": True, "confidence": boosted}

            ev_init = [{**evidence, "ts": now}] if evidence else []
            cur = conn.execute(
                """
                INSERT INTO kg_relationships(
                    user_id, source_entity_id, relation_type, target_entity_id, context_scope,
                    confidence, epistemic_level, evidence_json, status, version, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'active', 1, ?, ?)
                """,
                (self.user_id, src_id, rel, tgt_id, scope, conf, epistemic_level, json.dumps(ev_init), now, now),
            )
            rel_id = int(cur.lastrowid)
            conn.execute(
                """
                INSERT INTO kg_relationship_history(
                    relationship_id, user_id, action, previous_confidence, new_confidence,
                    previous_status, new_status, reason, recorded_at
                ) VALUES (?, ?, 'created', NULL, ?, NULL, 'active', ?, ?)
                """,
                (
                    rel_id,
                    self.user_id,
                    conf,
                    sanitize_intelligence_text((evidence or {}).get("note", "Initial observation"), 240),
                    now,
                ),
            )

            # Contradiction handling: oppose conflicting relation or replace exclusive preference in same scope
            opposing = OPPOSING_RELATIONS.get(rel)
            superseded_ids: List[int] = []
            if opposing:
                opp_rows = conn.execute(
                    """
                    SELECT id, confidence FROM kg_relationships
                    WHERE user_id=? AND source_entity_id=? AND relation_type=? AND target_entity_id=?
                      AND context_scope=? AND status='active' AND id != ?
                    """,
                    (self.user_id, src_id, opposing, tgt_id, scope, rel_id),
                ).fetchall()
                for orow in opp_rows:
                    if conf >= float(orow["confidence"]) or epistemic_level in ("explicit_fact", "confirmed_preference"):
                        conn.execute(
                            "UPDATE kg_relationships SET status='superseded', superseded_by=?, updated_at=? WHERE id=?",
                            (rel_id, now, orow["id"]),
                        )
                        conn.execute(
                            """
                            INSERT INTO kg_relationship_history(
                                relationship_id, user_id, action, previous_confidence, new_confidence,
                                previous_status, new_status, reason, recorded_at
                            ) VALUES (?, ?, 'superseded_by_contradiction', ?, ?, 'active', 'superseded', ?, ?)
                            """,
                            (orow["id"], self.user_id, orow["confidence"], orow["confidence"], f"Superseded by {rel} #{rel_id}", now),
                        )
                        superseded_ids.append(int(orow["id"]))

            if exclusive_in_scope:
                ex_rows = conn.execute(
                    """
                    SELECT id, confidence FROM kg_relationships
                    WHERE user_id=? AND source_entity_id=? AND relation_type=? AND target_entity_id != ?
                      AND context_scope=? AND status='active' AND id != ?
                    """,
                    (self.user_id, src_id, rel, tgt_id, scope, rel_id),
                ).fetchall()
                for erow in ex_rows:
                    if conf >= float(erow["confidence"]):
                        conn.execute(
                            "UPDATE kg_relationships SET status='superseded', superseded_by=?, updated_at=? WHERE id=?",
                            (rel_id, now, erow["id"]),
                        )
                        conn.execute(
                            """
                            INSERT INTO kg_relationship_history(
                                relationship_id, user_id, action, previous_confidence, new_confidence,
                                previous_status, new_status, reason, recorded_at
                            ) VALUES (?, ?, 'superseded_in_scope', ?, ?, 'active', 'superseded', ?, ?)
                            """,
                            (erow["id"], self.user_id, erow["confidence"], erow["confidence"], f"Updated in scope {scope}", now),
                        )
                        superseded_ids.append(int(erow["id"]))

            return {"ok": True, "id": rel_id, "created": True, "supersededIds": superseded_ids}

    def ingest_text_and_memory(
        self,
        text: str,
        source: str = "conversation",
        project: str = "",
        domain: str = "",
        memory_id: Optional[int] = None,
        epistemic_level: str = "observed_behaviour",
    ) -> List[int]:
        """Extract structured entity relationships from user statements or tool usage without duplicating raw memory."""
        clean = sanitize_intelligence_text(text, 600)
        if not clean:
            return []
        lower = clean.lower()
        scope = f"project:{canonicalize_name(project)}" if project else (f"domain:{domain.lower()}" if domain else "global")
        created_rel_ids: List[int] = []
        evidence = {"source": source, "note": clean[:180], "memoryId": memory_id}

        known_tools = [
            ("hermes", "tool", "Hermes Agent"),
            ("antigravity", "tool", "Antigravity IDE"),
            ("agy", "tool", "Antigravity IDE"),
            ("claude", "tool", "Claude Code"),
            ("opencode", "tool", "OpenCode"),
            ("chatgpt", "tool", "ChatGPT"),
            ("obs", "tool", "OBS Studio"),
            ("clipchamp", "tool", "Microsoft Clipchamp"),
            ("discord", "tool", "Discord"),
            ("unigram", "tool", "Unigram"),
            ("chrome", "tool", "Google Chrome"),
            ("python", "technology", "Python"),
            ("react", "technology", "React"),
            ("sqlite", "technology", "SQLite"),
            ("flutter", "technology", "Flutter"),
        ]

        if project:
            r = self.add_relationship(
                "user", "User", "WORKS_ON", "project", project,
                context_scope=scope, confidence=0.82, epistemic_level="observed_behaviour",
                evidence=evidence, source_memory_id=memory_id,
            )
            created_rel_ids.append(r["id"])

        for kw, ttype, tname in known_tools:
            if re.search(rf"\b{re.escape(kw)}\b", lower):
                rel = "USES_IN"
                conf = 0.68
                ep = epistemic_level
                if any(p in lower for p in ("best", "prefer", "use ", "pasand", "favorite", "always", "hamesha")):
                    rel = "PREFERS_FOR"
                    conf = 0.84 if epistemic_level in ("explicit_fact", "confirmed_preference") else 0.72
                elif any(p in lower for p in ("avoid", "hate", "don't use", "mat use", "nahi chahiye")):
                    rel = "AVOIDS_FOR"
                    conf = 0.80
                r = self.add_relationship(
                    "user", "User", rel, ttype, tname,
                    context_scope=scope, confidence=conf, epistemic_level=ep,
                    evidence=evidence, source_memory_id=memory_id,
                )
                created_rel_ids.append(r["id"])
                if domain:
                    r2 = self.add_relationship(
                        ttype, tname, "SUITABLE_FOR", "workflow", domain,
                        context_scope=f"domain:{domain}", confidence=conf, epistemic_level=ep,
                        evidence=evidence, source_memory_id=memory_id,
                    )
                    created_rel_ids.append(r2["id"])

        # Explicit preference phrase patterns ("prefer X over Y", "always use X for Y")
        m_pref = re.search(r"\b(?:prefer|always use|use)\s+([a-z0-9_.\- ]{2,35}?)\s+(?:for|in)\s+([a-z0-9_.\- ]{2,35})", lower)
        if m_pref:
            pref_item = m_pref.group(1).strip()
            ctx_item = m_pref.group(2).strip()
            r = self.add_relationship(
                "user", "User", "PREFERS_FOR", "approach", pref_item,
                context_scope=f"domain:{canonicalize_name(ctx_item)}",
                confidence=0.85,
                epistemic_level="explicit_fact",
                evidence=evidence,
                source_memory_id=memory_id,
            )
            created_rel_ids.append(r["id"])

        return created_rel_ids

    def retrieve_contextual(
        self,
        query: str = "",
        project: str = "",
        domain: str = "",
        include_superseded: bool = False,
        limit: int = 16,
    ) -> Dict[str, Any]:
        q_words = {w for w in re.findall(r"\w+", (query or "").lower()) if len(w) >= 2}
        proj_scope = f"project:{canonicalize_name(project)}" if project else ""
        dom_scope = f"domain:{canonicalize_name(domain)}" if domain else ""

        with self.store._lock, self.store._connect() as conn:
            ent_rows = conn.execute(
                "SELECT * FROM kg_entities WHERE user_id=? AND status='active' ORDER BY updated_at DESC LIMIT 120",
                (self.user_id,),
            ).fetchall()
            status_clause = "" if include_superseded else "AND r.status='active'"
            rel_rows = conn.execute(
                f"""
                SELECT r.*, s.name AS source_name, s.entity_type AS source_type,
                       t.name AS target_name, t.entity_type AS target_type
                FROM kg_relationships r
                JOIN kg_entities s ON r.source_entity_id = s.id
                JOIN kg_entities t ON r.target_entity_id = t.id
                WHERE r.user_id=? {status_clause}
                ORDER BY r.confidence DESC, r.updated_at DESC
                LIMIT 200
                """,
                (self.user_id,),
            ).fetchall()

        scored_edges: List[Tuple[float, Dict[str, Any]]] = []
        for r in rel_rows:
            edge_text = f"{r['source_name']} {r['relation_type']} {r['target_name']} {r['context_scope']}".lower()
            words = set(re.findall(r"\w+", edge_text))
            overlap = (len(q_words & words) / len(q_words)) if q_words else 0.25
            scope_boost = 0.0
            if proj_scope and r["context_scope"] == proj_scope:
                scope_boost += 0.45
            elif dom_scope and r["context_scope"] == dom_scope:
                scope_boost += 0.35
            elif r["context_scope"] == "global":
                scope_boost += 0.1
            elif (proj_scope or dom_scope) and r["context_scope"] not in ("global", proj_scope, dom_scope):
                scope_boost -= 0.12

            score = float(r["confidence"]) * 0.6 + overlap * 0.4 + scope_boost
            if q_words and overlap == 0 and scope_boost <= 0.1 and float(r["confidence"]) < 0.78:
                continue

            scored_edges.append(
                (
                    score,
                    {
                        "id": r["id"],
                        "source": {"id": r["source_entity_id"], "type": r["source_type"], "name": r["source_name"]},
                        "relation": r["relation_type"],
                        "target": {"id": r["target_entity_id"], "type": r["target_type"], "name": r["target_name"]},
                        "contextScope": r["context_scope"],
                        "confidence": round(float(r["confidence"]), 3),
                        "epistemicLevel": r["epistemic_level"],
                        "status": r["status"],
                        "version": r["version"],
                        "evidence": json.loads(r["evidence_json"] or "[]"),
                        "relevanceScore": round(score, 3),
                        "updatedAt": r["updated_at"],
                    },
                )
            )

        scored_edges.sort(key=lambda x: x[0], reverse=True)
        entities = [
            {
                "id": e["id"],
                "type": e["entity_type"],
                "name": e["name"],
                "description": e["description"],
                "confidence": round(float(e["confidence"]), 3),
                "epistemicLevel": e["epistemic_level"],
                "sourceMemoryId": e["source_memory_id"],
                "evidence": json.loads(e["evidence_json"] or "[]"),
                "updatedAt": e["updated_at"],
            }
            for e in ent_rows
        ]
        return {
            "entities": entities,
            "relationships": [item for _, item in scored_edges[: max(1, min(limit, 80))]],
            "totalEntities": len(entities),
            "totalRelationships": len(rel_rows),
        }

    def get_relationship_history(self, relationship_id: int) -> List[Dict[str, Any]]:
        with self.store._lock, self.store._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM kg_relationship_history WHERE user_id=? AND relationship_id=? ORDER BY recorded_at DESC",
                (self.user_id, int(relationship_id)),
            ).fetchall()
        return [dict(r) for r in rows]

    def delete_relationship(self, rel_id: int) -> bool:
        with self.store._lock, self.store._connect() as conn:
            cur = conn.execute("DELETE FROM kg_relationships WHERE user_id=? AND id=?", (self.user_id, int(rel_id)))
            return cur.rowcount > 0
