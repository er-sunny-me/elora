"""Safe, additive SQLite schema migrations and rollback utilities for User Intelligence."""
from datetime import datetime, timezone
import json
import os
import re
import sqlite3
import time
from typing import Any, Dict, List, Optional


INTELLIGENCE_SCHEMA_VERSION = 3

# Epistemic levels strictly separating explicit facts from guesses/predictions
EPISTEMIC_LEVELS = (
    "explicit_fact",
    "confirmed_preference",
    "inferred_preference",
    "observed_behaviour",
    "detected_pattern",
    "hypothesis",
    "prediction",
)

AUTONOMY_LEVELS = {
    0: "L0: Observe",
    1: "L1: Learn",
    2: "L2: Predict",
    3: "L3: Recommend",
    4: "L4: Execute authorized actions",
}

# Security: never store credentials or infer sensitive personal traits
SENSITIVE_TEXT_RE = re.compile(
    r"(sk-[a-zA-Z0-9_-]{12,}|AIza[0-9A-Za-z_-]{20,}|tvly-[a-zA-Z0-9_-]{10,}|"
    r"ghp_[a-zA-Z0-9]{20,}|-----BEGIN [A-Z ]*PRIVATE KEY-----|"
    r"\b(?:password|passwd|secret_key|api_key|token|otp|cvv|ssn)\s*[:=]\s*\S+)",
    re.IGNORECASE,
)

INJECTION_MARKERS_RE = re.compile(
    r"(\bignore\s+(?:all\s+)?(?:previous|prior)\s+instructions\b|"
    r"\bsystem\s+prompt\b|<\s*/?\s*system\b|\bact\s+as\s+root\b)",
    re.IGNORECASE,
)


def now_utc_ms() -> int:
    return int(time.time() * 1000)


def local_iso_timestamp(ts_ms: Optional[int] = None) -> str:
    sec = (ts_ms if ts_ms is not None else now_utc_ms()) / 1000.0
    return datetime.fromtimestamp(sec, tz=timezone.utc).astimezone().isoformat()


def sanitize_intelligence_text(text: str, max_len: int = 800) -> str:
    """Strip credentials, prompt-injection patterns, and control chars before persisting or prompting."""
    cleaned = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", " ", str(text or "")).strip()
    if not cleaned:
        return ""
    cleaned = SENSITIVE_TEXT_RE.sub("[REDACTED_SECRET]", cleaned)
    cleaned = INJECTION_MARKERS_RE.sub("[FILTERED_DIRECTIVE]", cleaned)
    return cleaned[:max_len]


def ensure_intelligence_schema(conn: sqlite3.Connection) -> None:
    """Apply additive, backward-compatible tables and indexes without altering existing data."""
    conn.execute("PRAGMA foreign_keys = ON")
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS schema_migrations (
            version INTEGER PRIMARY KEY,
            description TEXT NOT NULL,
            applied_at INTEGER NOT NULL
        );

        CREATE TABLE IF NOT EXISTS intelligence_controls (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL,
            updated_at INTEGER NOT NULL
        );

        CREATE TABLE IF NOT EXISTS kg_entities (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id TEXT NOT NULL DEFAULT 'local_user',
            entity_type TEXT NOT NULL,
            name TEXT NOT NULL,
            canonical_name TEXT NOT NULL,
            description TEXT NOT NULL DEFAULT '',
            confidence REAL NOT NULL DEFAULT 0.6,
            epistemic_level TEXT NOT NULL DEFAULT 'observed_behaviour',
            source_memory_id INTEGER,
            evidence_json TEXT NOT NULL DEFAULT '[]',
            attributes_json TEXT NOT NULL DEFAULT '{}',
            status TEXT NOT NULL DEFAULT 'active',
            created_at INTEGER NOT NULL,
            updated_at INTEGER NOT NULL,
            UNIQUE(user_id, entity_type, canonical_name),
            FOREIGN KEY(source_memory_id) REFERENCES memories(id) ON DELETE SET NULL
        );
        CREATE INDEX IF NOT EXISTS idx_kg_entities_user_type ON kg_entities(user_id, entity_type, status);

        CREATE TABLE IF NOT EXISTS kg_relationships (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id TEXT NOT NULL DEFAULT 'local_user',
            source_entity_id INTEGER NOT NULL,
            relation_type TEXT NOT NULL,
            target_entity_id INTEGER NOT NULL,
            context_scope TEXT NOT NULL DEFAULT 'global',
            confidence REAL NOT NULL DEFAULT 0.6,
            epistemic_level TEXT NOT NULL DEFAULT 'observed_behaviour',
            evidence_json TEXT NOT NULL DEFAULT '[]',
            status TEXT NOT NULL DEFAULT 'active',
            superseded_by INTEGER,
            version INTEGER NOT NULL DEFAULT 1,
            created_at INTEGER NOT NULL,
            updated_at INTEGER NOT NULL,
            FOREIGN KEY(source_entity_id) REFERENCES kg_entities(id) ON DELETE CASCADE,
            FOREIGN KEY(target_entity_id) REFERENCES kg_entities(id) ON DELETE CASCADE
        );
        CREATE INDEX IF NOT EXISTS idx_kg_rel_lookup ON kg_relationships(user_id, source_entity_id, relation_type, status);
        CREATE INDEX IF NOT EXISTS idx_kg_rel_target ON kg_relationships(user_id, target_entity_id, status);

        CREATE TABLE IF NOT EXISTS kg_relationship_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            relationship_id INTEGER NOT NULL,
            user_id TEXT NOT NULL DEFAULT 'local_user',
            action TEXT NOT NULL,
            previous_confidence REAL,
            new_confidence REAL,
            previous_status TEXT,
            new_status TEXT,
            reason TEXT NOT NULL DEFAULT '',
            recorded_at INTEGER NOT NULL,
            FOREIGN KEY(relationship_id) REFERENCES kg_relationships(id) ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS temporal_observations (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id TEXT NOT NULL DEFAULT 'local_user',
            event_hash TEXT NOT NULL,
            source TEXT NOT NULL,
            domain TEXT NOT NULL DEFAULT 'general',
            activity TEXT NOT NULL,
            project TEXT NOT NULL DEFAULT '',
            tool_name TEXT NOT NULL DEFAULT '',
            timezone_name TEXT NOT NULL DEFAULT 'local',
            local_iso TEXT NOT NULL,
            hour_of_day INTEGER NOT NULL,
            day_of_week INTEGER NOT NULL,
            duration_ms INTEGER NOT NULL DEFAULT 0,
            success INTEGER NOT NULL DEFAULT 1,
            metadata_json TEXT NOT NULL DEFAULT '{}',
            observed_at INTEGER NOT NULL,
            UNIQUE(user_id, event_hash)
        );
        CREATE INDEX IF NOT EXISTS idx_temp_obs_time ON temporal_observations(user_id, observed_at DESC);
        CREATE INDEX IF NOT EXISTS idx_temp_obs_pattern ON temporal_observations(user_id, domain, day_of_week, hour_of_day);

        CREATE TABLE IF NOT EXISTS behaviour_changes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id TEXT NOT NULL DEFAULT 'local_user',
            change_type TEXT NOT NULL,
            domain TEXT NOT NULL DEFAULT 'general',
            subject TEXT NOT NULL,
            summary TEXT NOT NULL,
            classification TEXT NOT NULL DEFAULT 'temporary_deviation',
            confidence REAL NOT NULL DEFAULT 0.5,
            support_count INTEGER NOT NULL DEFAULT 1,
            baseline_json TEXT NOT NULL DEFAULT '{}',
            recent_json TEXT NOT NULL DEFAULT '{}',
            status TEXT NOT NULL DEFAULT 'monitoring',
            detected_at INTEGER NOT NULL,
            updated_at INTEGER NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_beh_changes ON behaviour_changes(user_id, status, updated_at DESC);

        CREATE TABLE IF NOT EXISTS goals (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id TEXT NOT NULL DEFAULT 'local_user',
            title TEXT NOT NULL,
            canonical_title TEXT NOT NULL,
            horizon TEXT NOT NULL DEFAULT 'short_term',
            project TEXT NOT NULL DEFAULT '',
            description TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'active',
            progress_pct REAL NOT NULL DEFAULT 0.0,
            confidence REAL NOT NULL DEFAULT 0.85,
            epistemic_level TEXT NOT NULL DEFAULT 'explicit_fact',
            milestones_json TEXT NOT NULL DEFAULT '[]',
            blockers_json TEXT NOT NULL DEFAULT '[]',
            dependencies_json TEXT NOT NULL DEFAULT '[]',
            revision_history_json TEXT NOT NULL DEFAULT '[]',
            created_at INTEGER NOT NULL,
            updated_at INTEGER NOT NULL,
            completed_at INTEGER,
            UNIQUE(user_id, canonical_title)
        );
        CREATE INDEX IF NOT EXISTS idx_goals_user_status ON goals(user_id, status, updated_at DESC);

        CREATE TABLE IF NOT EXISTS goal_progress (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            goal_id INTEGER NOT NULL,
            user_id TEXT NOT NULL DEFAULT 'local_user',
            note TEXT NOT NULL,
            delta_pct REAL NOT NULL DEFAULT 0.0,
            source_event TEXT NOT NULL DEFAULT 'observation',
            recorded_at INTEGER NOT NULL,
            FOREIGN KEY(goal_id) REFERENCES goals(id) ON DELETE CASCADE
        );
        CREATE INDEX IF NOT EXISTS idx_goal_progress_goal ON goal_progress(goal_id, recorded_at DESC);

        CREATE TABLE IF NOT EXISTS recommendations (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id TEXT NOT NULL DEFAULT 'local_user',
            category TEXT NOT NULL DEFAULT 'next_action',
            title TEXT NOT NULL,
            rationale TEXT NOT NULL,
            suggested_action TEXT NOT NULL DEFAULT '',
            action_risk TEXT NOT NULL DEFAULT 'low',
            autonomy_level INTEGER NOT NULL DEFAULT 3,
            context_project TEXT NOT NULL DEFAULT '',
            goal_id INTEGER,
            score REAL NOT NULL DEFAULT 0.5,
            confidence REAL NOT NULL DEFAULT 0.5,
            interruption_cost REAL NOT NULL DEFAULT 0.3,
            epistemic_level TEXT NOT NULL DEFAULT 'prediction',
            evidence_json TEXT NOT NULL DEFAULT '[]',
            status TEXT NOT NULL DEFAULT 'pending',
            outcome_note TEXT NOT NULL DEFAULT '',
            created_at INTEGER NOT NULL,
            resolved_at INTEGER,
            FOREIGN KEY(goal_id) REFERENCES goals(id) ON DELETE SET NULL
        );
        CREATE INDEX IF NOT EXISTS idx_rec_status ON recommendations(user_id, status, score DESC);

        CREATE TABLE IF NOT EXISTS prediction_evaluations (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id TEXT NOT NULL DEFAULT 'local_user',
            prediction_type TEXT NOT NULL,
            subject TEXT NOT NULL,
            predicted_outcome TEXT NOT NULL,
            actual_outcome TEXT NOT NULL DEFAULT '',
            stated_confidence REAL NOT NULL DEFAULT 0.5,
            was_correct INTEGER,
            recommendation_id INTEGER,
            evaluated_at INTEGER NOT NULL,
            FOREIGN KEY(recommendation_id) REFERENCES recommendations(id) ON DELETE SET NULL
        );
        CREATE INDEX IF NOT EXISTS idx_pred_eval_type ON prediction_evaluations(user_id, prediction_type, evaluated_at DESC);

        CREATE TABLE IF NOT EXISTS causal_hypotheses (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id TEXT NOT NULL DEFAULT 'local_user',
            phenomenon TEXT NOT NULL,
            proposed_cause TEXT NOT NULL,
            counterfactual TEXT NOT NULL DEFAULT '',
            relationship_nature TEXT NOT NULL DEFAULT 'correlation_only',
            supporting_evidence_json TEXT NOT NULL DEFAULT '[]',
            contradicting_evidence_json TEXT NOT NULL DEFAULT '[]',
            competing_causes_json TEXT NOT NULL DEFAULT '[]',
            confidence REAL NOT NULL DEFAULT 0.35,
            epistemic_level TEXT NOT NULL DEFAULT 'hypothesis',
            status TEXT NOT NULL DEFAULT 'tentative',
            created_at INTEGER NOT NULL,
            updated_at INTEGER NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_causal_user ON causal_hypotheses(user_id, status, updated_at DESC);

        CREATE TABLE IF NOT EXISTS user_model_entries (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id TEXT NOT NULL DEFAULT 'local_user',
            section TEXT NOT NULL,
            model_key TEXT NOT NULL,
            value TEXT NOT NULL,
            context_scope TEXT NOT NULL DEFAULT 'global',
            epistemic_level TEXT NOT NULL DEFAULT 'inferred_preference',
            confidence REAL NOT NULL DEFAULT 0.5,
            evidence_json TEXT NOT NULL DEFAULT '[]',
            correction_history_json TEXT NOT NULL DEFAULT '[]',
            status TEXT NOT NULL DEFAULT 'active',
            created_at INTEGER NOT NULL,
            updated_at INTEGER NOT NULL,
            UNIQUE(user_id, section, model_key, context_scope)
        );
        CREATE INDEX IF NOT EXISTS idx_user_model_sec ON user_model_entries(user_id, section, status);

        CREATE TABLE IF NOT EXISTS learning_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id TEXT NOT NULL DEFAULT 'local_user',
            batch_id TEXT NOT NULL,
            event_hash TEXT NOT NULL,
            stage_reached TEXT NOT NULL DEFAULT 'observed',
            source TEXT NOT NULL,
            summary TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'completed',
            affected_records_json TEXT NOT NULL DEFAULT '{}',
            latency_ms REAL NOT NULL DEFAULT 0.0,
            error_text TEXT NOT NULL DEFAULT '',
            created_at INTEGER NOT NULL,
            UNIQUE(user_id, event_hash)
        );
        CREATE INDEX IF NOT EXISTS idx_learn_batch ON learning_events(user_id, batch_id, created_at DESC);

        CREATE TABLE IF NOT EXISTS intelligence_metrics (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id TEXT NOT NULL DEFAULT 'local_user',
            metric_name TEXT NOT NULL,
            metric_value REAL NOT NULL,
            model_version TEXT NOT NULL DEFAULT 'v1',
            details_json TEXT NOT NULL DEFAULT '{}',
            recorded_at INTEGER NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_intel_metrics ON intelligence_metrics(user_id, metric_name, recorded_at DESC);

        CREATE TABLE IF NOT EXISTS model_versions (
            version TEXT PRIMARY KEY,
            provider_config_json TEXT NOT NULL DEFAULT '{}',
            calibration_params_json TEXT NOT NULL DEFAULT '{}',
            status TEXT NOT NULL DEFAULT 'active',
            notes TEXT NOT NULL DEFAULT '',
            created_at INTEGER NOT NULL
        );

        CREATE TABLE IF NOT EXISTS projects (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id TEXT NOT NULL DEFAULT 'local_user',
            name TEXT NOT NULL,
            canonical_name TEXT NOT NULL,
            root_path TEXT NOT NULL DEFAULT '',
            description TEXT NOT NULL DEFAULT '',
            last_agent TEXT NOT NULL DEFAULT '',
            last_session_id TEXT NOT NULL DEFAULT '',
            last_session_title TEXT NOT NULL DEFAULT '',
            last_mode TEXT NOT NULL DEFAULT 'interactive',
            last_prompt TEXT NOT NULL DEFAULT '',
            last_summary TEXT NOT NULL DEFAULT '',
            open_count INTEGER NOT NULL DEFAULT 1,
            status TEXT NOT NULL DEFAULT 'active',
            metadata_json TEXT NOT NULL DEFAULT '{}',
            created_at INTEGER NOT NULL,
            last_active_at INTEGER NOT NULL,
            UNIQUE(user_id, canonical_name)
        );
        CREATE INDEX IF NOT EXISTS idx_projects_active ON projects(user_id, status, last_active_at DESC);

        CREATE TABLE IF NOT EXISTS project_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            project_id INTEGER NOT NULL,
            user_id TEXT NOT NULL DEFAULT 'local_user',
            agent_id TEXT NOT NULL DEFAULT '',
            session_id TEXT NOT NULL DEFAULT '',
            mode TEXT NOT NULL DEFAULT 'interactive',
            working_dir TEXT NOT NULL DEFAULT '',
            action TEXT NOT NULL DEFAULT 'session_started',
            prompt_snippet TEXT NOT NULL DEFAULT '',
            summary TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'active',
            metadata_json TEXT NOT NULL DEFAULT '{}',
            recorded_at INTEGER NOT NULL,
            FOREIGN KEY(project_id) REFERENCES projects(id) ON DELETE CASCADE
        );
        CREATE INDEX IF NOT EXISTS idx_proj_hist ON project_history(project_id, recorded_at DESC);

        CREATE TABLE IF NOT EXISTS coding_sessions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id TEXT NOT NULL DEFAULT 'local_user',
            project_id INTEGER,
            agent_id TEXT NOT NULL,
            session_key TEXT NOT NULL,
            session_title TEXT NOT NULL DEFAULT '',
            working_dir TEXT NOT NULL DEFAULT '',
            last_summary TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'active',
            is_external_discovered INTEGER NOT NULL DEFAULT 0,
            created_at INTEGER NOT NULL,
            last_used_at INTEGER NOT NULL,
            UNIQUE(user_id, agent_id, session_key),
            FOREIGN KEY(project_id) REFERENCES projects(id) ON DELETE SET NULL
        );
        CREATE INDEX IF NOT EXISTS idx_coding_sess_used ON coding_sessions(user_id, last_used_at DESC);

        CREATE TABLE IF NOT EXISTS vault_credentials (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id TEXT NOT NULL DEFAULT 'local_user',
            label TEXT NOT NULL,
            site_url TEXT NOT NULL DEFAULT '',
            domain TEXT NOT NULL DEFAULT '',
            username_enc TEXT NOT NULL DEFAULT '',
            email_enc TEXT NOT NULL DEFAULT '',
            password_enc TEXT NOT NULL DEFAULT '',
            notes TEXT NOT NULL DEFAULT '',
            created_at INTEGER NOT NULL,
            updated_at INTEGER NOT NULL,
            last_used_at INTEGER
        );
        CREATE INDEX IF NOT EXISTS idx_vault_domain ON vault_credentials(user_id, domain);
        """
    )
    now = now_utc_ms()
    conn.execute(
        "INSERT OR IGNORE INTO schema_migrations(version, description, applied_at) VALUES (?, ?, ?)",
        (INTELLIGENCE_SCHEMA_VERSION, "Next-Gen User Intelligence + Projects + Blind DPAPI Password Vault", now),
    )
    defaults = {
        "learning_paused": "false",
        "max_autonomy_level": "3",
        "allow_llm_enrichment": "true",
        "consent_temporal_tracking": "true",
        "consent_proactive_recommendations": "true",
        "active_model_version": "intel-v1",
    }
    for k, v in defaults.items():
        conn.execute(
            "INSERT OR IGNORE INTO intelligence_controls(key, value, updated_at) VALUES (?, ?, ?)",
            (k, v, now),
        )
    conn.execute(
        """
        INSERT OR IGNORE INTO model_versions(version, provider_config_json, calibration_params_json, status, notes, created_at)
        VALUES ('intel-v1', '{}', '{"slope": 1.0, "bias": 0.0}', 'active', 'Baseline calibrated intelligence engine', ?)
        """,
        (now,),
    )


def backup_database_before_migration(db_path: str) -> Optional[str]:
    """Create a safety snapshot copy inside 02_Database/Backups (or adjacent) before schema upgrades."""
    if not db_path or db_path == ":memory:" or not os.path.isfile(db_path):
        return None
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    parent_dir = os.path.dirname(os.path.abspath(db_path))
    backups_dir = os.path.join(parent_dir, "Backups")
    if os.path.basename(parent_dir) == "02_Database":
        os.makedirs(backups_dir, exist_ok=True)
        bak_path = os.path.join(backups_dir, f"rose_memory.db.bak_{stamp}")
    else:
        bak_path = f"{db_path}.bak_{stamp}"
    if os.path.exists(bak_path):
        return bak_path
    try:
        src = sqlite3.connect(db_path)
        dst = sqlite3.connect(bak_path)
        src.backup(dst)
        dst.close()
        src.close()
        return bak_path
    except Exception:
        return None
