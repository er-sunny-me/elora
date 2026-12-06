"""Project Memory, Project History & Resumable Coding Agent Session Tracker."""
import glob
import json
import os
import re
import sqlite3
import subprocess
from typing import Any, Dict, List, Optional

from src.intelligence.knowledge_graph import canonicalize_name
from src.intelligence.schema import now_utc_ms, sanitize_intelligence_text


_ANSI_RE = re.compile(r"\x1B\[[0-?]*[ -/]*[@-~]")
CODING_AGENT_IDS = {"hermes", "antigravity", "claude", "opencode", "cursor", "vscode", "grok"}


def _infer_project_name(project: str = "", working_dir: str = "") -> str:
    clean_proj = sanitize_intelligence_text(project, 100)
    if clean_proj:
        return clean_proj
    w = os.path.normpath(working_dir.strip()) if working_dir.strip() else ""
    if w and w not in (".", "\\", "/"):
        base = os.path.basename(w)
        if base:
            return base[:100]
    return "default_workspace"


class ProjectSessionTracker:
    """Persists coding projects, chronological project history, and agent session IDs for seamless resume."""

    def __init__(self, store, user_id: str = "local_user", kg: Any = None, user_model: Any = None):
        self.store = store
        self.user_id = user_id
        self.kg = kg
        self.user_model = user_model

    def record_session_activity(
        self,
        agent_id: str,
        project: str = "",
        working_dir: str = "",
        session_id: str = "",
        session_title: str = "",
        mode: str = "interactive",
        action: str = "session_activity",
        prompt: str = "",
        summary: str = "",
        status: str = "active",
        metadata: Optional[Dict[str, Any]] = None,
        is_external: bool = False,
    ) -> Dict[str, Any]:
        now = now_utc_ms()
        clean_agent = sanitize_intelligence_text(agent_id, 50).lower() or "unknown"
        clean_dir = os.path.abspath(os.path.expanduser(working_dir.strip())) if working_dir.strip() and os.path.isdir(os.path.expanduser(working_dir.strip())) else sanitize_intelligence_text(working_dir, 260)
        proj_name = _infer_project_name(project=project, working_dir=clean_dir)
        cproj = canonicalize_name(proj_name)
        clean_sess = sanitize_intelligence_text(session_id, 140)
        clean_title = sanitize_intelligence_text(session_title or clean_sess or f"{clean_agent} ({proj_name})", 160)
        clean_prompt = sanitize_intelligence_text(prompt, 320)
        clean_sum = sanitize_intelligence_text(summary, 500)
        clean_mode = (mode or "interactive").strip().lower()

        with self.store._lock, self.store._connect() as conn:
            row = conn.execute(
                "SELECT * FROM projects WHERE user_id=? AND canonical_name=?",
                (self.user_id, cproj),
            ).fetchone()

            if row:
                project_id = int(row["id"])
                conn.execute(
                    """
                    UPDATE projects
                    SET root_path = CASE WHEN ? != '' THEN ? ELSE root_path END,
                        last_agent = CASE WHEN ? != '' THEN ? ELSE last_agent END,
                        last_session_id = CASE WHEN ? != '' THEN ? ELSE last_session_id END,
                        last_session_title = CASE WHEN ? != '' THEN ? ELSE last_session_title END,
                        last_mode = ?,
                        last_prompt = CASE WHEN ? != '' THEN ? ELSE last_prompt END,
                        last_summary = CASE WHEN ? != '' THEN ? ELSE last_summary END,
                        open_count = open_count + 1,
                        status = 'active',
                        last_active_at = ?
                    WHERE id = ?
                    """,
                    (
                        clean_dir, clean_dir,
                        clean_agent, clean_agent,
                        clean_sess, clean_sess,
                        clean_title, clean_title,
                        clean_mode,
                        clean_prompt, clean_prompt,
                        clean_sum, clean_sum,
                        now,
                        project_id,
                    ),
                )
            else:
                cur = conn.execute(
                    """
                    INSERT INTO projects(
                        user_id, name, canonical_name, root_path, description, last_agent,
                        last_session_id, last_session_title, last_mode, last_prompt, last_summary,
                        open_count, status, metadata_json, created_at, last_active_at
                    ) VALUES (?, ?, ?, ?, '', ?, ?, ?, ?, ?, ?, 1, 'active', ?, ?, ?)
                    """,
                    (
                        self.user_id,
                        proj_name,
                        cproj,
                        clean_dir,
                        clean_agent,
                        clean_sess,
                        clean_title,
                        clean_mode,
                        clean_prompt,
                        clean_sum,
                        json.dumps(metadata or {}),
                        now,
                        now,
                    ),
                )
                project_id = int(cur.lastrowid)

            hist_id = int(
                conn.execute(
                    """
                    INSERT INTO project_history(
                        project_id, user_id, agent_id, session_id, mode, working_dir,
                        action, prompt_snippet, summary, status, metadata_json, recorded_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        project_id,
                        self.user_id,
                        clean_agent,
                        clean_sess,
                        clean_mode,
                        clean_dir,
                        sanitize_intelligence_text(action, 80),
                        clean_prompt,
                        clean_sum,
                        status,
                        json.dumps(metadata or {}),
                        now,
                    ),
                ).lastrowid
            )

            sess_key = clean_sess or f"{clean_agent}:{cproj}:{clean_mode}"
            conn.execute(
                """
                INSERT INTO coding_sessions(
                    user_id, project_id, agent_id, session_key, session_title, working_dir,
                    last_summary, status, is_external_discovered, created_at, last_used_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(user_id, agent_id, session_key) DO UPDATE SET
                    project_id = COALESCE(excluded.project_id, project_id),
                    session_title = CASE WHEN excluded.session_title != '' THEN excluded.session_title ELSE session_title END,
                    working_dir = CASE WHEN excluded.working_dir != '' THEN excluded.working_dir ELSE working_dir END,
                    last_summary = CASE WHEN excluded.last_summary != '' THEN excluded.last_summary ELSE last_summary END,
                    status = excluded.status,
                    last_used_at = excluded.last_used_at
                """,
                (
                    self.user_id,
                    project_id,
                    clean_agent,
                    sess_key,
                    clean_title,
                    clean_dir,
                    clean_sum,
                    status,
                    1 if is_external else 0,
                    now,
                    now,
                ),
            )

        # Link cleanly into Knowledge Graph & Personal User Model (no duplication of raw text)
        scope = f"project:{cproj}"
        if self.kg is not None and proj_name != "default_workspace":
            try:
                self.kg.add_relationship(
                    "user", "User", "WORKS_ON", "project", proj_name,
                    context_scope=scope, confidence=0.88, epistemic_level="observed_behaviour",
                    evidence={"source": "project_tracker", "note": f"{clean_agent} in {clean_dir or proj_name}"},
                )
                if clean_agent in CODING_AGENT_IDS:
                    self.kg.add_relationship(
                        "user", "User", "USES_IN", "tool", clean_agent,
                        context_scope=scope, confidence=0.80, epistemic_level="observed_behaviour",
                        evidence={"source": "project_tracker", "note": f"Session: {clean_title}"},
                    )
            except Exception:
                pass

        if self.user_model is not None and proj_name != "default_workspace":
            try:
                self.user_model.upsert_entry(
                    "current_projects",
                    f"project_{cproj}",
                    f"{proj_name} ({clean_dir or clean_agent})",
                    context_scope=scope,
                    epistemic_level="observed_behaviour",
                    confidence=0.85,
                    evidence={"source": "project_tracker", "note": clean_sum or clean_prompt or action},
                )
            except Exception:
                pass

        return {
            "ok": True,
            "projectId": project_id,
            "historyId": hist_id,
            "project": proj_name,
            "agent": clean_agent,
            "sessionKey": sess_key,
            "workingDir": clean_dir,
        }

    def discover_external_sessions(self, sync_into_db: bool = True) -> List[Dict[str, Any]]:
        """Read-only scan of existing local Claude Code, Hermes, and OpenCode sessions on this PC."""
        discovered: List[Dict[str, Any]] = []

        # 1. Claude Code sessions (~/.claude/projects/<encoded-cwd>/<uuid>.jsonl)
        claude_root = os.path.join(os.path.expanduser("~"), ".claude", "projects")
        if os.path.isdir(claude_root):
            try:
                files = glob.glob(os.path.join(claude_root, "*", "*.jsonl"))
                files.sort(key=lambda p: os.path.getmtime(p), reverse=True)
                for fpath in files[:8]:
                    sid = os.path.splitext(os.path.basename(fpath))[0]
                    folder_tok = os.path.basename(os.path.dirname(fpath))
                    # Decode best-effort e.g. D--gema -> D:\gema or basename
                    guess_proj = folder_tok.replace("--", os.sep)
                    discovered.append(
                        {
                            "agent": "claude",
                            "sessionId": sid,
                            "title": f"Claude session {sid[:8]}",
                            "workspace": guess_proj,
                            "mtime": int(os.path.getmtime(fpath) * 1000),
                        }
                    )
            except Exception:
                pass

        # 2. OpenCode SQLite sessions (~/.local/share/opencode/opencode.db)
        oc_db = os.path.join(os.path.expanduser("~"), ".local", "share", "opencode", "opencode.db")
        if os.path.isfile(oc_db):
            try:
                conn = sqlite3.connect(f"file:{oc_db}?mode=ro", uri=True, timeout=1.5)
                conn.row_factory = sqlite3.Row
                tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
                if "session" in tables:
                    cols = {r[1] for r in conn.execute("PRAGMA table_info(session)").fetchall()}
                    sel_dir = "directory" if "directory" in cols else "'' AS directory"
                    sel_title = "title" if "title" in cols else "id AS title"
                    order_col = "time_updated" if "time_updated" in cols else "rowid"
                    rows = conn.execute(
                        f"SELECT id, {sel_title}, {sel_dir} FROM session ORDER BY {order_col} DESC LIMIT 6"
                    ).fetchall()
                    for r in rows:
                        discovered.append(
                            {
                                "agent": "opencode",
                                "sessionId": str(r["id"]),
                                "title": str(r["title"] or r["id"]),
                                "workspace": str(r["directory"] or ""),
                                "mtime": 0,
                            }
                        )
                conn.close()
            except Exception:
                pass

        # 3. Hermes recent sessions (`hermes sessions list --limit 6`)
        hermes_exe = os.path.join(os.environ.get("LOCALAPPDATA", ""), "hermes", "bin", "hermes.exe")
        if os.path.isfile(hermes_exe):
            try:
                proc = subprocess.run(
                    [hermes_exe, "sessions", "list", "--limit", "6"],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=5,
                    creationflags=subprocess.CREATE_NO_WINDOW,
                )
                for line in (proc.stdout or "").splitlines():
                    clean = _ANSI_RE.sub("", line).strip()
                    m = re.search(r"(local-[a-zA-Z0-9]+|[0-9]{8}_[0-9]{6}_[a-zA-Z0-9]+)\s*$", clean)
                    if m:
                        sid = m.group(1)
                        title = clean[: m.start()].strip(" │|-")[:80]
                        discovered.append(
                            {
                                "agent": "hermes",
                                "sessionId": sid,
                                "title": title or sid,
                                "workspace": "",
                                "mtime": 0,
                            }
                        )
            except Exception:
                pass

        if sync_into_db and discovered:
            now = now_utc_ms()
            with self.store._lock, self.store._connect() as conn:
                for item in discovered:
                    conn.execute(
                        """
                        INSERT INTO coding_sessions(
                            user_id, project_id, agent_id, session_key, session_title, working_dir,
                            last_summary, status, is_external_discovered, created_at, last_used_at
                        ) VALUES (?, NULL, ?, ?, ?, ?, '', 'available', 1, ?, ?)
                        ON CONFLICT(user_id, agent_id, session_key) DO NOTHING
                        """,
                        (
                            self.user_id,
                            item["agent"],
                            item["sessionId"],
                            sanitize_intelligence_text(item["title"], 160),
                            sanitize_intelligence_text(item["workspace"], 240),
                            now,
                            item["mtime"] or now,
                        ),
                    )
        return discovered

    def list_projects(self, query: str = "", limit: int = 20) -> List[Dict[str, Any]]:
        q = (query or "").strip().lower()
        with self.store._lock, self.store._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM projects WHERE user_id=? ORDER BY last_active_at DESC LIMIT ?",
                (self.user_id, int(limit)),
            ).fetchall()
            out: List[Dict[str, Any]] = []
            for r in rows:
                hay = f"{r['name']} {r['root_path']} {r['last_agent']} {r['last_summary']}".lower()
                if q and q not in hay:
                    continue
                hist_rows = conn.execute(
                    "SELECT * FROM project_history WHERE project_id=? ORDER BY recorded_at DESC LIMIT 8",
                    (r["id"],),
                ).fetchall()
                out.append(
                    {
                        "id": r["id"],
                        "name": r["name"],
                        "rootPath": r["root_path"],
                        "lastAgent": r["last_agent"],
                        "lastSessionId": r["last_session_id"],
                        "lastSessionTitle": r["last_session_title"],
                        "lastMode": r["last_mode"],
                        "lastPrompt": r["last_prompt"],
                        "lastSummary": r["last_summary"],
                        "openCount": r["open_count"],
                        "status": r["status"],
                        "lastActiveAt": r["last_active_at"],
                        "history": [
                            {
                                "id": h["id"],
                                "agentId": h["agent_id"],
                                "sessionId": h["session_id"],
                                "mode": h["mode"],
                                "workingDir": h["working_dir"],
                                "action": h["action"],
                                "promptSnippet": h["prompt_snippet"],
                                "summary": h["summary"],
                                "recordedAt": h["recorded_at"],
                            }
                            for h in hist_rows
                        ],
                    }
                )
        return out

    def list_sessions(self, agent_id: str = "", limit: int = 25) -> List[Dict[str, Any]]:
        sql = "SELECT * FROM coding_sessions WHERE user_id=?"
        params: List[Any] = [self.user_id]
        if agent_id.strip():
            sql += " AND lower(agent_id)=lower(?)"
            params.append(agent_id.strip())
        sql += " ORDER BY last_used_at DESC LIMIT ?"
        params.append(int(limit))
        with self.store._lock, self.store._connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [
            {
                "id": r["id"],
                "projectId": r["project_id"],
                "agentId": r["agent_id"],
                "sessionKey": r["session_key"],
                "sessionTitle": r["session_title"],
                "workingDir": r["working_dir"],
                "lastSummary": r["last_summary"],
                "status": r["status"],
                "isExternal": bool(r["is_external_discovered"]),
                "lastUsedAt": r["last_used_at"],
            }
            for r in rows
        ]

    def get_resume_plan(
        self,
        project_query: str = "",
        agent: str = "",
        session: str = "",
        working_dir: str = "",
    ) -> Dict[str, Any]:
        """Resolve remembered project, last coding agent app, exact directory, and session ID to resume from."""
        projects = self.list_projects(limit=50)
        matched_proj = None
        pq = (project_query or "").strip().lower()
        wq = os.path.normpath(working_dir.strip()).lower() if working_dir.strip() else ""

        if pq and pq not in ("last", "latest", "recent"):
            for p in projects:
                if p["name"].lower() == pq or canonicalize_name(p["name"]) == canonicalize_name(pq):
                    matched_proj = p
                    break
            if not matched_proj:
                for p in projects:
                    if pq in p["name"].lower() or pq in p["rootPath"].lower():
                        matched_proj = p
                        break
        elif wq:
            for p in projects:
                if p["rootPath"] and os.path.normpath(p["rootPath"]).lower() == wq:
                    matched_proj = p
                    break

        if not matched_proj and projects and (not pq or pq in ("last", "latest", "recent")):
            matched_proj = projects[0]

        eff_agent = (agent or "").strip().lower()
        eff_dir = working_dir.strip()
        eff_session = session.strip()
        if matched_proj:
            eff_agent = eff_agent or matched_proj["lastAgent"]
            eff_dir = eff_dir or matched_proj["rootPath"]
            eff_session = eff_session or matched_proj["lastSessionId"] or "latest"

        # If session still missing for CLI agent, check coding_sessions
        if not eff_session and eff_agent:
            sess_rows = self.list_sessions(agent_id=eff_agent, limit=1)
            if sess_rows:
                eff_session = sess_rows[0]["sessionKey"]
                eff_dir = eff_dir or sess_rows[0]["workingDir"]

        return {
            "found": matched_proj is not None or bool(eff_session),
            "project": matched_proj,
            "agent": eff_agent or "auto",
            "session": eff_session or "latest",
            "workingDir": eff_dir,
            "lastSummary": matched_proj["lastSummary"] if matched_proj else "",
            "lastPrompt": matched_proj["lastPrompt"] if matched_proj else "",
            "recentHistory": matched_proj["history"] if matched_proj else [],
        }

    def delete_project(self, project_id: int) -> bool:
        with self.store._lock, self.store._connect() as conn:
            cur = conn.execute("DELETE FROM projects WHERE user_id=? AND id=?", (self.user_id, int(project_id)))
            return cur.rowcount > 0
