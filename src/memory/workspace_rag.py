"""Incremental SQLite FTS5 workspace indexer and local codebase/docs search (RAG)."""
import contextlib
import json
import logging
import os
import re
import sqlite3
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger("rose.rag")

_SKIP_DIRS = frozenset({
    ".git",
    ".hg",
    ".svn",
    "node_modules",
    ".venv",
    "venv",
    "__pycache__",
    "dist",
    "build",
    ".mypy_cache",
    ".pytest_cache",
    ".ruff_cache",
    "backups",
    "hud_profile",
})

_TEXT_EXTS = frozenset({
    ".py",
    ".ts",
    ".tsx",
    ".js",
    ".jsx",
    ".mjs",
    ".cjs",
    ".json",
    ".md",
    ".txt",
    ".css",
    ".scss",
    ".html",
    ".ps1",
    ".psm1",
    ".bat",
    ".sh",
    ".yaml",
    ".yml",
    ".toml",
    ".ini",
    ".cfg",
    ".sql",
    ".csv",
})

_MAX_FILE_BYTES = 512 * 1024
_CHUNK_LINES = 45
_CHUNK_OVERLAP = 10
_SENSITIVE_FILENAMES = frozenset({".env", "settings.json", "id_rsa", "id_ed25519", "secrets.json"})
_SYMBOL_RE = re.compile(r"^\s*(?:async\s+)?(?:def|class|function|export\s+(?:async\s+)?function|interface|type)\s+([A-Za-z0-9_]+)|^\s*#{1,3}\s+(.+)$")


def _default_roots() -> List[str]:
    from src.core.paths import REPO_ROOT
    from src.core.workspace_manager import detect_desktop_dir, get_workspace_paths

    repo_root = str(REPO_ROOT)
    ws_root = get_workspace_paths()["root"]
    candidates = [repo_root, ws_root]
    out: List[str] = []
    seen = set()
    for p in candidates:
        ap = os.path.abspath(p)
        low = ap.lower()
        if low not in seen and os.path.isdir(ap):
            seen.add(low)
            out.append(ap)
    return out


def get_suggested_roots() -> List[Dict[str, str]]:
    """Preset local roots shown as 1-click toggles in the Web UI."""
    from src.core.paths import REPO_ROOT
    from src.core.workspace_manager import detect_desktop_dir, get_workspace_paths

    repo_root = str(REPO_ROOT)
    ws_root = get_workspace_paths()["root"]
    desktop = detect_desktop_dir()
    downloads = os.path.join(os.path.expanduser("~"), "Downloads")
    presets = [
        {"label": "Elora Repo", "path": repo_root},
        {"label": "Rose Workspace", "path": ws_root},
        {"label": "Desktop", "path": desktop},
        {"label": "Downloads", "path": downloads},
    ]
    return [p for p in presets if p["path"] and os.path.isdir(p["path"])]


def _is_sensitive_file(path: str) -> bool:
    base = os.path.basename(path).lower()
    if base in _SENSITIVE_FILENAMES or base.startswith(".env.") and base != ".env.example":
        return True
    if base.endswith((".pem", ".key", ".pfx", ".p12", ".kdbx", ".db", ".sqlite", ".sqlite3")):
        return True
    return False


def _sanitize_fts_query(query: str) -> str:
    tokens = re.findall(r"[A-Za-z0-9_]+", str(query or ""))
    tokens = [t for t in tokens if len(t) >= 2]
    if not tokens:
        return ""
    if len(tokens) == 1:
        return f'"{tokens[0]}"*'
    return " AND ".join(f'"{t}"*' for t in tokens[:8])


def _extract_chunks(text: str) -> List[Tuple[int, int, str, str]]:
    lines = text.splitlines()
    if not lines:
        return []
    chunks: List[Tuple[int, int, str, str]] = []
    last_symbol = ""
    line_symbols: List[str] = []
    for ln in lines:
        m = _SYMBOL_RE.match(ln)
        if m:
            sym = (m.group(1) or m.group(2) or "").strip()
            if sym:
                last_symbol = sym[:80]
        line_symbols.append(last_symbol)

    step = max(1, _CHUNK_LINES - _CHUNK_OVERLAP)
    idx = 0
    n = len(lines)
    while idx < n:
        end = min(n, idx + _CHUNK_LINES)
        block = "\n".join(lines[idx:end]).strip()
        if block:
            sym_hint = ""
            for j in range(idx, end):
                m = _SYMBOL_RE.match(lines[j])
                if m:
                    sym_hint = (m.group(1) or m.group(2) or "").strip()[:80]
                    break
            if not sym_hint:
                sym_hint = line_symbols[idx]
            chunks.append((idx + 1, end, sym_hint, block))
        if end >= n:
            break
        idx += step
    return chunks


class WorkspaceRagIndex:
    """Fast incremental SQLite FTS5 index for local codebases, notes, and workspaces."""

    def __init__(self, db_path: Optional[str] = None, roots: Optional[List[str]] = None):
        if db_path:
            self.db_path = db_path
        else:
            from src.core.workspace_manager import get_workspace_paths

            self.db_path = os.path.join(get_workspace_paths()["db_dir"], "workspace_index.db")
        os.makedirs(os.path.dirname(os.path.abspath(self.db_path)), exist_ok=True)
        self._lock = threading.RLock()
        self._indexing = False
        self._default_roots = [os.path.abspath(r) for r in (roots if roots is not None else _default_roots()) if r]
        self._init_db()

    @contextlib.contextmanager
    def _connect(self):
        conn = sqlite3.connect(self.db_path, timeout=20.0)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _init_db(self) -> None:
        with self._lock, self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS rag_meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS rag_files (
                    path TEXT PRIMARY KEY,
                    root TEXT NOT NULL,
                    rel_path TEXT NOT NULL,
                    mtime_ns INTEGER NOT NULL,
                    size INTEGER NOT NULL,
                    chunk_count INTEGER NOT NULL DEFAULT 0
                );
                CREATE VIRTUAL TABLE IF NOT EXISTS rag_chunks USING fts5(
                    path UNINDEXED,
                    root UNINDEXED,
                    rel_path,
                    start_line UNINDEXED,
                    end_line UNINDEXED,
                    symbol_hint,
                    content,
                    tokenize='unicode61'
                );
                """
            )
            row = conn.execute("SELECT value FROM rag_meta WHERE key='roots'").fetchone()
            if not row:
                conn.execute(
                    "INSERT OR REPLACE INTO rag_meta(key, value) VALUES('roots', ?)",
                    (json.dumps(self._default_roots),),
                )

    def get_roots(self) -> List[str]:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT value FROM rag_meta WHERE key='roots'").fetchone()
            if not row:
                return list(self._default_roots)
            try:
                data = json.loads(row["value"])
                return [str(p) for p in data if isinstance(p, str) and os.path.isdir(p)]
            except Exception:
                return list(self._default_roots)

    def set_roots(self, roots: List[str]) -> Dict[str, Any]:
        cleaned: List[str] = []
        seen = set()
        for r in roots or []:
            ap = os.path.abspath(str(r or "").strip())
            if ap and ap.lower() not in seen and os.path.isdir(ap):
                seen.add(ap.lower())
                cleaned.append(ap)
        with self._lock, self._connect() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO rag_meta(key, value) VALUES('roots', ?)",
                (json.dumps(cleaned),),
            )
        return self.status()

    def _iter_indexable_files(self, roots: List[str]) -> List[Tuple[str, str, str, int, int]]:
        items: List[Tuple[str, str, str, int, int]] = []
        for root in roots:
            if not os.path.isdir(root):
                continue
            for dirpath, dirnames, filenames in os.walk(root):
                dirnames[:] = [
                    d for d in dirnames
                    if d.lower() not in _SKIP_DIRS and not d.startswith(".")
                ]
                for fname in filenames:
                    ext = os.path.splitext(fname)[1].lower()
                    if ext not in _TEXT_EXTS and fname.lower() != ".env.example":
                        continue
                    full = os.path.abspath(os.path.join(dirpath, fname))
                    if _is_sensitive_file(full):
                        continue
                    try:
                        st = os.stat(full)
                    except OSError:
                        continue
                    if st.st_size <= 0 or st.st_size > _MAX_FILE_BYTES:
                        continue
                    rel = os.path.relpath(full, root).replace("\\", "/")
                    items.append((full, root, rel, int(st.st_mtime_ns), int(st.st_size)))
        return items

    def index_roots(self, roots: Optional[List[str]] = None, force: bool = False) -> Dict[str, Any]:
        t0 = time.perf_counter()
        target_roots = (
            [os.path.abspath(r) for r in roots if r and os.path.isdir(r)]
            if roots is not None
            else self.get_roots()
        )
        with self._lock:
            self._indexing = True
        try:
            disk_files = self._iter_indexable_files(target_roots)
            disk_paths = {item[0] for item in disk_files}
            indexed_files = 0
            skipped_files = 0
            removed_files = 0

            with self._lock, self._connect() as conn:
                existing_rows = {
                    r["path"]: (int(r["mtime_ns"]), int(r["size"]), str(r["root"]))
                    for r in conn.execute("SELECT path, mtime_ns, size, root FROM rag_files").fetchall()
                }
                # Prune removed files under active roots (or all deleted paths)
                for old_path in list(existing_rows.keys()):
                    if old_path not in disk_paths:
                        conn.execute("DELETE FROM rag_chunks WHERE path = ?", (old_path,))
                        conn.execute("DELETE FROM rag_files WHERE path = ?", (old_path,))
                        removed_files += 1

                for full, root, rel, mtime_ns, size in disk_files:
                    prev = existing_rows.get(full)
                    if not force and prev is not None and prev[0] == mtime_ns and prev[1] == size:
                        skipped_files += 1
                        continue
                    try:
                        with open(full, "r", encoding="utf-8", errors="ignore") as f:
                            text = f.read()
                    except OSError:
                        continue
                    if "\x00" in text:
                        continue
                    chunks = _extract_chunks(text)
                    conn.execute("DELETE FROM rag_chunks WHERE path = ?", (full,))
                    for s_ln, e_ln, sym_hint, block in chunks:
                        conn.execute(
                            "INSERT INTO rag_chunks(path, root, rel_path, start_line, end_line, symbol_hint, content) "
                            "VALUES (?, ?, ?, ?, ?, ?, ?)",
                            (full, root, rel, s_ln, e_ln, sym_hint, block),
                        )
                    conn.execute(
                        "INSERT OR REPLACE INTO rag_files(path, root, rel_path, mtime_ns, size, chunk_count) "
                        "VALUES (?, ?, ?, ?, ?, ?)",
                        (full, root, rel, mtime_ns, size, len(chunks)),
                    )
                    indexed_files += 1

                now_ms = int(time.time() * 1000)
                conn.execute(
                    "INSERT OR REPLACE INTO rag_meta(key, value) VALUES('last_indexed_at', ?)",
                    (str(now_ms),),
                )
                total_chunks = int(conn.execute("SELECT COUNT(*) FROM rag_chunks").fetchone()[0])
                total_files = int(conn.execute("SELECT COUNT(*) FROM rag_files").fetchone()[0])

            elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)
            return {
                "ok": True,
                "indexedFiles": indexed_files,
                "skippedFiles": skipped_files,
                "removedFiles": removed_files,
                "totalFiles": total_files,
                "totalChunks": total_chunks,
                "elapsedMs": elapsed_ms,
                "roots": target_roots,
            }
        finally:
            with self._lock:
                self._indexing = False

    def search(
        self,
        query: str,
        root: Optional[str] = None,
        top_k: int = 8,
    ) -> Dict[str, Any]:
        t0 = time.perf_counter()
        q = str(query or "").strip()
        if not q:
            return {"ok": False, "error": "query is required.", "hits": []}
        limit = max(1, min(int(top_k or 8), 25))
        fts_q = _sanitize_fts_query(q)
        root_filter = os.path.abspath(root) if root and str(root).strip() else ""

        hits: List[Dict[str, Any]] = []
        with self._lock, self._connect() as conn:
            if fts_q:
                sql = (
                    "SELECT path, root, rel_path, start_line, end_line, symbol_hint, "
                    "substr(content, 1, 520) AS snippet, bm25(rag_chunks) AS rank "
                    "FROM rag_chunks WHERE rag_chunks MATCH ? "
                )
                params: List[Any] = [fts_q]
                if root_filter:
                    sql += "AND root = ? "
                    params.append(root_filter)
                sql += "ORDER BY rank LIMIT ?"
                params.append(limit)
                try:
                    rows = conn.execute(sql, params).fetchall()
                except sqlite3.OperationalError:
                    rows = []
            else:
                rows = []

            if not rows:
                like = f"%{q[:80]}%"
                sql2 = (
                    "SELECT path, root, rel_path, start_line, end_line, symbol_hint, "
                    "substr(content, 1, 520) AS snippet, 0.0 AS rank "
                    "FROM rag_chunks WHERE (content LIKE ? OR rel_path LIKE ? OR symbol_hint LIKE ?) "
                )
                params2: List[Any] = [like, like, like]
                if root_filter:
                    sql2 += "AND root = ? "
                    params2.append(root_filter)
                sql2 += "LIMIT ?"
                params2.append(limit)
                rows = conn.execute(sql2, params2).fetchall()

            for r in rows:
                hits.append(
                    {
                        "path": r["path"],
                        "root": r["root"],
                        "relPath": r["rel_path"],
                        "startLine": int(r["start_line"]),
                        "endLine": int(r["end_line"]),
                        "symbolHint": r["symbol_hint"] or "",
                        "snippet": r["snippet"] or "",
                        "score": round(abs(float(r["rank"] or 0.0)), 3),
                    }
                )

        elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)
        return {"ok": True, "query": q, "elapsedMs": elapsed_ms, "hits": hits}

    def status(self) -> Dict[str, Any]:
        with self._lock, self._connect() as conn:
            file_count = int(conn.execute("SELECT COUNT(*) FROM rag_files").fetchone()[0])
            chunk_count = int(conn.execute("SELECT COUNT(*) FROM rag_chunks").fetchone()[0])
            row = conn.execute("SELECT value FROM rag_meta WHERE key='last_indexed_at'").fetchone()
            last_ms = int(row["value"]) if row and str(row["value"]).isdigit() else None
        return {
            "ok": True,
            "dbPath": self.db_path,
            "roots": self.get_roots(),
            "suggestedRoots": get_suggested_roots(),
            "fileCount": file_count,
            "chunkCount": chunk_count,
            "lastIndexedAt": last_ms,
            "indexing": self._indexing,
        }
