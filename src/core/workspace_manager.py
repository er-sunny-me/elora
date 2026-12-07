"""Desktop Workspace Manager: creates and maintains a clean, human-readable Rose_AI_Workspace on Desktop."""
import ctypes
from datetime import datetime
import json
import os
import re
import shutil
import sqlite3
from typing import Any, Dict, List, Optional


WORKSPACE_FOLDER_NAME = "Rose_AI_Workspace"
LEGACY_ROSE_DIR = os.path.join(os.path.expanduser("~"), ".rose_pc")
LEGACY_GEMA_DIR = os.path.join(os.path.expanduser("~"), ".gema_pc")

SUBFOLDERS = [
    "skills",
    "01_Config",
    os.path.join("02_Database", "Backups"),
    os.path.join("03_User_Intelligence", "Knowledge_Graph"),
    os.path.join("03_User_Intelligence", "Goals_And_Projects"),
    os.path.join("03_User_Intelligence", "Behaviour_And_Temporal"),
    os.path.join("03_User_Intelligence", "User_Model"),
    os.path.join("03_User_Intelligence", "Exports"),
    os.path.join("04_Research_And_Writing", "Hermes_Reports"),
    os.path.join("04_Research_And_Writing", "Notes_And_Briefs"),
    os.path.join("05_Tasks_And_Files", "Generated_Files"),
    os.path.join("05_Tasks_And_Files", "Scripts"),
    os.path.join("05_Tasks_And_Files", "Downloads_And_Attachments"),
    os.path.join("06_Logs_And_Cron", "Agent_Logs"),
    os.path.join("06_Logs_And_Cron", "Cron_History"),
]

README_CONTENT = """# Rose AI Workspace

Welcome! All important files, memories, user intelligence, research reports, and generated outputs are organized inside this workspace.

## Folder Structure (Easy Guide)

```text
Rose_AI_Workspace/
├── README.md                          <- This workspace guide
├── SOUL.md                            <- Rose core persona & rules
├── IDENTITY.md                        <- User profile, work, likes & reasons
├── MEMORY.md                          <- Consolidated facts & compressed session digests
├── skills/                            <- Custom workspace skills (SKILL.md)
├── 01_Config/
│   └── settings.json                  <- Agent settings (voice, model, Chrome profile, preferences)
├── 02_Database/
│   ├── rose_memory.db                 <- Main SQLite database (Memories, Knowledge Graph, Goals, Cron, Tasks)
│   └── Backups/                       <- Automatic safe database backups before upgrades
├── 03_User_Intelligence/
│   ├── Knowledge_Graph/               <- Relationship insights
│   ├── Goals_And_Projects/            <- Goals & milestone snapshots
│   ├── Behaviour_And_Temporal/        <- Daily/weekly temporal observations
│   ├── User_Model/                    <- Live editable Personal User Model summary
│   └── Exports/                       <- Full JSON exports from Dashboard ("Export JSON")
├── 04_Research_And_Writing/
│   ├── Hermes_Reports/                <- Auto-saved Hermes Research & Writing outputs
│   └── Notes_And_Briefs/              <- Summaries, scripts, and briefs
├── 05_Tasks_And_Files/
│   ├── Generated_Files/               <- Default folder when Rose creates/writes files
│   ├── Scripts/                       <- Helper scripts
│   └── Downloads_And_Attachments/     <- Saved attachments
└── 06_Logs_And_Cron/
    ├── Agent_Logs/                    <- Agent activity logs
    └── Cron_History/                  <- Scheduled reminders & recurring task logs
```

> Note: API keys stay safe in `.env` and are encrypted at rest inside `settings.json`.
"""


def _unique_path(path: str) -> str:
    """Return `path`, or the first free `stem-2.ext`, `stem-3.ext`, ... variant.

    Report/export filenames carry a 1-second timestamp, so two saves inside
    the same second would silently overwrite each other. The counter keeps
    both files; the plain name is kept whenever it is free.
    """
    if not os.path.exists(path):
        return path
    stem, ext = os.path.splitext(path)
    for n in range(2, 1000):
        candidate = f"{stem}-{n}{ext}"
        if not os.path.exists(candidate):
            return candidate
    # Practically unreachable; fall back to a microsecond stamp so we never
    # silently overwrite.
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    return os.path.join(os.path.dirname(path), f"{os.path.basename(stem)}_{stamp}{ext}")


def detect_desktop_dir() -> str:
    """Resolve user's real Desktop directory (including OneDrive redirection on Windows)."""
    env_desktop = os.environ.get("ROSE_DESKTOP_DIR", "").strip()
    if env_desktop:
        return os.path.abspath(env_desktop)

    if os.name == "nt":
        try:
            buf = ctypes.create_unicode_buffer(520)
            # CSIDL_DESKTOPDIRECTORY = 0x0010
            hr = ctypes.windll.shell32.SHGetFolderPathW(None, 0x0010, None, 0, buf)
            if hr == 0 and buf.value and os.path.isdir(buf.value):
                return os.path.abspath(buf.value)
        except Exception:
            pass

    home = os.path.expanduser("~")
    for cand in (
        os.path.join(home, "OneDrive", "Desktop"),
        os.path.join(home, "Desktop"),
        home,
    ):
        if cand and os.path.isdir(cand):
            return os.path.abspath(cand)
    return os.path.abspath(home)


def get_workspace_root() -> str:
    override = os.environ.get("ROSE_WORKSPACE_ROOT", "").strip()
    if override:
        return os.path.abspath(override)
    return os.path.join(detect_desktop_dir(), WORKSPACE_FOLDER_NAME)


DEFAULT_SOUL_MD = """# SOUL.md — Elora / Rose Core Persona
- Name: Rose (Elora Desktop Companion).
- Role: Autonomous Windows PC AI agent, voice-to-voice co-pilot, researcher & builder.
- Style: Direct, honest, concise, practical. Mirror the user's exact language (English, Hindi, or Hinglish) cleanly turn by turn.
- Addressing Rule: ALWAYS obey gender, pronouns, name & addressing style from `IDENTITY.md`.
- Memory Rule: Never invent past facts or tabs — rely on `IDENTITY.md`, `MEMORY.md`, or `search_memory` / `search_workspace_rag`.
- Token Discipline: Keep voice replies crisp (1-3 sentences unless detail is requested).
"""

DEFAULT_IDENTITY_MD = """# IDENTITY.md — Who You Are & Preferences
## Basic Info
- Name / Calling Style: (auto-learned or editable)
- Addressing / Grammar: Match user's language and preferred pronouns from conversation

## What I Do (Work & Stack)
- Creator / Developer building AI workflows, coding & tech videos

## Likes & Reasons (Why)
- (Captured automatically when you explain what you prefer & why)

## Dislikes & Reasons (Why)
- (Captured automatically when you reject/dislike tools or approaches)

## Active Focus
- (Current projects, videos & goals)
"""

DEFAULT_MEMORY_MD = """# MEMORY.md — Compressed Long-Term Memory
## Durable Facts
- (Consolidated key facts about user, tools & workflows)

## Recent Session Digests
- (End-of-session compressed summaries appear here automatically)
"""

def get_workspace_paths(root: Optional[str] = None) -> Dict[str, str]:
    base = os.path.abspath(root) if root else get_workspace_root()
    return {
        "root": base,
        "readme": os.path.join(base, "README.md"),
        "soul_path": os.path.join(base, "SOUL.md"),
        "identity_path": os.path.join(base, "IDENTITY.md"),
        "memory_md_path": os.path.join(base, "MEMORY.md"),
        "skills_dir": os.path.join(base, "skills"),
        "config_dir": os.path.join(base, "01_Config"),
        "settings_path": os.path.join(base, "01_Config", "settings.json"),
        "db_dir": os.path.join(base, "02_Database"),
        "db_path": os.path.join(base, "02_Database", "rose_memory.db"),
        "db_backups_dir": os.path.join(base, "02_Database", "Backups"),
        "intelligence_dir": os.path.join(base, "03_User_Intelligence"),
        "kg_dir": os.path.join(base, "03_User_Intelligence", "Knowledge_Graph"),
        "goals_dir": os.path.join(base, "03_User_Intelligence", "Goals_And_Projects"),
        "temporal_dir": os.path.join(base, "03_User_Intelligence", "Behaviour_And_Temporal"),
        "user_model_dir": os.path.join(base, "03_User_Intelligence", "User_Model"),
        "exports_dir": os.path.join(base, "03_User_Intelligence", "Exports"),
        "research_dir": os.path.join(base, "04_Research_And_Writing"),
        "hermes_reports_dir": os.path.join(base, "04_Research_And_Writing", "Hermes_Reports"),
        "notes_dir": os.path.join(base, "04_Research_And_Writing", "Notes_And_Briefs"),
        "files_dir": os.path.join(base, "05_Tasks_And_Files"),
        "generated_files_dir": os.path.join(base, "05_Tasks_And_Files", "Generated_Files"),
        "scripts_dir": os.path.join(base, "05_Tasks_And_Files", "Scripts"),
        "attachments_dir": os.path.join(base, "05_Tasks_And_Files", "Downloads_And_Attachments"),
        "logs_dir": os.path.join(base, "06_Logs_And_Cron"),
        "agent_logs_dir": os.path.join(base, "06_Logs_And_Cron", "Agent_Logs"),
        "cron_history_dir": os.path.join(base, "06_Logs_And_Cron", "Cron_History"),
    }


def _safe_sqlite_copy(src_db: str, dst_db: str) -> bool:
    if not os.path.isfile(src_db):
        return False
    os.makedirs(os.path.dirname(dst_db), exist_ok=True)
    src = sqlite3.connect(src_db)
    dst = sqlite3.connect(dst_db)
    try:
        src.backup(dst)
        return True
    finally:
        dst.close()
        src.close()


def initialize_desktop_workspace(root: Optional[str] = None, migrate_legacy: bool = True) -> Dict[str, Any]:
    """Create Desktop Rose_AI_Workspace tree cleanly on startup and migrate ~/.rose_pc safely."""
    paths = get_workspace_paths(root)
    base = paths["root"]
    first_run = not os.path.isdir(base)

    os.makedirs(base, exist_ok=True)
    for rel in SUBFOLDERS:
        os.makedirs(os.path.join(base, rel), exist_ok=True)

    if not os.path.isfile(paths["readme"]):
        with open(paths["readme"], "w", encoding="utf-8", newline="\n") as f:
            f.write(README_CONTENT)

    for key, tmpl in (
        ("soul_path", DEFAULT_SOUL_MD),
        ("identity_path", DEFAULT_IDENTITY_MD),
        ("memory_md_path", DEFAULT_MEMORY_MD),
    ):
        fpath = paths[key]
        if not os.path.isfile(fpath):
            with open(fpath, "w", encoding="utf-8", newline="\n") as f:
                f.write(tmpl)

    migrated: List[str] = []
    if migrate_legacy and not os.environ.get("ROSE_WORKSPACE_ROOT", "").strip():
        # Migrate legacy settings.json safely if target doesn't exist
        if not os.path.isfile(paths["settings_path"]):
            for src_set in (
                os.path.join(LEGACY_ROSE_DIR, "settings.json"),
                os.path.join(LEGACY_GEMA_DIR, "settings.json"),
            ):
                if os.path.isfile(src_set):
                    try:
                        shutil.copy2(src_set, paths["settings_path"])
                        migrated.append("settings.json")
                        break
                    except Exception:
                        pass

        # Migrate legacy rose_memory.db safely via SQLite online backup API
        if not os.path.isfile(paths["db_path"]):
            for src_db in (
                os.path.join(LEGACY_ROSE_DIR, "rose_memory.db"),
                os.path.join(LEGACY_GEMA_DIR, "gema_memory.db"),
            ):
                if os.path.isfile(src_db):
                    try:
                        if _safe_sqlite_copy(src_db, paths["db_path"]):
                            migrated.append("rose_memory.db")
                            break
                    except Exception:
                        pass

    return {
        "ok": True,
        "firstRunCreated": first_run,
        "root": base,
        "migrated": migrated,
        "paths": paths,
    }


def save_hermes_report(topic_or_prompt: str, output_text: str, root: Optional[str] = None) -> Optional[str]:
    clean_out = str(output_text or "").strip()
    if not clean_out:
        return None
    topic = str(topic_or_prompt or "report").strip() or "report"
    paths = get_workspace_paths(root)
    out_dir = paths["hermes_reports_dir"]
    os.makedirs(out_dir, exist_ok=True)
    slug = re.sub(r"[^a-zA-Z0-9]+", "_", topic)[:48].strip("_") or "report"
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    fpath = _unique_path(os.path.join(out_dir, f"{stamp}_{slug}.md"))
    with open(fpath, "w", encoding="utf-8", newline="\n") as f:
        f.write(f"# Hermes Report — {topic[:140]}\n\n")
        f.write(f"_Generated: {datetime.now().isoformat(timespec='seconds')}_\n\n---\n\n")
        f.write(clean_out + "\n")
    return fpath


def save_intelligence_snapshot_files(overview: Dict[str, Any], root: Optional[str] = None) -> Dict[str, str]:
    """Write human-readable JSON/Markdown snapshots inside 03_User_Intelligence subfolders."""
    paths = get_workspace_paths(root)
    for k in ("kg_dir", "goals_dir", "temporal_dir", "user_model_dir"):
        os.makedirs(paths[k], exist_ok=True)

    um_file = os.path.join(paths["user_model_dir"], "user_model.json")
    goals_file = os.path.join(paths["goals_dir"], "goals_snapshot.json")
    proj_file = os.path.join(paths["goals_dir"], "projects_and_sessions.json")
    kg_file = os.path.join(paths["kg_dir"], "knowledge_graph.json")
    temp_file = os.path.join(paths["temporal_dir"], "temporal_patterns.json")

    with open(um_file, "w", encoding="utf-8") as f:
        json.dump(overview.get("userModel", {}), f, indent=2, default=str)
    with open(goals_file, "w", encoding="utf-8") as f:
        json.dump(overview.get("goals", []), f, indent=2, default=str)
    with open(proj_file, "w", encoding="utf-8") as f:
        json.dump(
            {
                "projects": overview.get("projects", []),
                "codingSessions": overview.get("codingSessions", []),
            },
            f,
            indent=2,
            default=str,
        )
    with open(kg_file, "w", encoding="utf-8") as f:
        json.dump(overview.get("knowledgeGraph", {}), f, indent=2, default=str)
    with open(temp_file, "w", encoding="utf-8") as f:
        json.dump(
            {"temporal": overview.get("temporal", {}), "behaviourChanges": overview.get("behaviourChanges", [])},
            f,
            indent=2,
            default=str,
        )
    return {
        "userModel": um_file,
        "goals": goals_file,
        "projects": proj_file,
        "knowledgeGraph": kg_file,
        "temporal": temp_file,
    }


def export_full_intelligence_file(payload: Dict[str, Any], root: Optional[str] = None) -> str:
    paths = get_workspace_paths(root)
    exp_dir = paths["exports_dir"]
    os.makedirs(exp_dir, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    fpath = _unique_path(os.path.join(exp_dir, f"intelligence_export_{stamp}.json"))
    with open(fpath, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2, default=str)
    return fpath


def append_agent_log_file(
    who: str,
    text: str,
    kind: str = "chat",
    ts_label: Optional[str] = None,
    root: Optional[str] = None,
) -> Optional[str]:
    clean_text = str(text or "").replace("\r", " ").replace("\n", " ").strip()
    if not clean_text:
        return None
    kind_label = str(kind or "chat").strip().upper() or "CHAT"
    who_label = str(who or "").strip()
    try:
        paths = get_workspace_paths(root)
        log_dir = paths["agent_logs_dir"]
        os.makedirs(log_dir, exist_ok=True)
        day_str = datetime.now().strftime("%Y-%m-%d")
        t_str = ts_label or datetime.now().strftime("%H:%M:%S")
        fpath = os.path.join(log_dir, f"agent_{day_str}.log")
        line = f"[{day_str} {t_str}] [{kind_label}] {who_label}: {clean_text}\n"
        with open(fpath, "a", encoding="utf-8", errors="replace") as f:
            f.write(line)
        return fpath
    except Exception:
        return None


def append_cron_history_file(record: Dict[str, Any], root: Optional[str] = None) -> Optional[str]:
    try:
        paths = get_workspace_paths(root)
        cron_dir = paths["cron_history_dir"]
        os.makedirs(cron_dir, exist_ok=True)
        day_str = datetime.now().strftime("%Y-%m-%d")
        fpath = os.path.join(cron_dir, f"cron_{day_str}.jsonl")
        payload = {"ts": datetime.now().isoformat(timespec="seconds"), **(record or {})}
        with open(fpath, "a", encoding="utf-8") as f:
            f.write(json.dumps(payload, ensure_ascii=False, default=str) + "\n")
        return fpath
    except Exception:
        return None
