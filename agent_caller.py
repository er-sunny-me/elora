"""PC Capability Discovery & Multi-Domain Agent Calling (Hermes, Claude, OpenCode, Antigravity, Desktop & Research)."""
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from typing import Any, Callable, Dict, List, Optional, Tuple


_ANSI_RE = re.compile(r"\x1B\[[0-?]*[ -/]*[@-~]")
_APPS_CACHE: Tuple[float, List[Tuple[str, str]]] = (0.0, [])
_CODEX_EXE_CACHE: Tuple[float, Optional[str]] = (0.0, None)
_OPENCODE_MODELS_CACHE: Tuple[float, List[str]] = (0.0, [])


def _strip_ansi(text: str) -> str:
    return _ANSI_RE.sub("", text or "").strip()


def _find_codex_appx_exe(force: bool = False) -> Optional[str]:
    """Locate codex.exe shipped inside the Windows Store OpenAI.Codex package."""
    global _CODEX_EXE_CACHE
    ts, cached = _CODEX_EXE_CACHE
    now = time.monotonic()
    if not force and (now - ts) < 300.0 and (cached is None or os.path.isfile(cached)):
        if ts > 0.0:
            return cached
    found: Optional[str] = None
    if os.name == "nt":
        try:
            proc = subprocess.run(
                [
                    "powershell",
                    "-NoProfile",
                    "-Command",
                    "(Get-AppxPackage OpenAI.Codex -ErrorAction SilentlyContinue | Select-Object -First 1 -ExpandProperty InstallLocation)",
                ],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=8,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
            loc = (proc.stdout or "").strip()
            if loc:
                cand = os.path.join(loc, "app", "resources", "codex.exe")
                if os.path.isfile(cand):
                    found = cand
        except Exception:
            found = None
    _CODEX_EXE_CACHE = (now, found)
    return found


def _find_cli(names: List[str], extra_paths: Optional[List[str]] = None) -> Optional[str]:
    for name in names:
        found = shutil.which(name)
        if found:
            return found
    for raw_path in extra_paths or []:
        p = os.path.expandvars(os.path.expanduser(raw_path))
        if p and os.path.isfile(p):
            return p
    if any(n.lower().startswith("codex") for n in names):
        return _find_codex_appx_exe()
    return None


def _wrap_cli_cmd(exe: str, args: List[str]) -> List[str]:
    lower = exe.lower()
    if lower.endswith(".ps1"):
        return ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", exe, *args]
    if lower.endswith((".cmd", ".bat")):
        return ["cmd", "/c", exe, *args]
    return [exe, *args]


def _get_start_apps(force: bool = False) -> List[Tuple[str, str]]:
    global _APPS_CACHE
    ts, cached = _APPS_CACHE
    now = time.monotonic()
    if not force and cached and (now - ts) < 300.0:
        return cached
    try:
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-Command", "Get-StartApps | ConvertTo-Json -Compress"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        raw = (proc.stdout or "").strip()
        if raw:
            # PowerShell ConvertTo-Json may emit literal control chars.
            try:
                parsed = json.loads(raw)
            except ValueError:
                parsed = json.loads(raw, strict=False)
            if isinstance(parsed, dict):
                parsed = [parsed]
            out: List[Tuple[str, str]] = []
            for item in parsed:
                if isinstance(item, dict):
                    n = str(item.get("Name", "")).strip()
                    aid = str(item.get("AppID", "")).strip()
                    if n and aid:
                        out.append((n, aid))
            _APPS_CACHE = (now, out)
            return out
    except Exception:
        pass
    return cached


def _match_start_app(candidates: List[str], start_apps: List[Tuple[str, str]]) -> Optional[Tuple[str, str]]:
    for cand in candidates:
        cl = cand.lower()
        for name, aid in start_apps:
            if name.lower() == cl:
                return (name, aid)
        for name, aid in start_apps:
            if cl in name.lower():
                return (name, aid)
    return None


AGENT_CATALOG: List[Dict[str, Any]] = [
    {
        "id": "hermes",
        "label": "Hermes Agent",
        "aliases": ["hermes", "hermes-agent", "nous hermes"],
        "domains": ["research", "writing", "coding", "automation"],
        "cliNames": ["hermes", "hermes.exe"],
        "extraPaths": [
            r"%LOCALAPPDATA%\hermes\bin\hermes.exe",
            r"%LOCALAPPDATA%\hermes\bin\hermes.cmd",
            r"%LOCALAPPDATA%\hermes\hermes-agent\venv\Scripts\hermes.exe",
            r"%LOCALAPPDATA%\hermes\hermes-agent\.venv\Scripts\hermes.exe",
            r"~\.local\bin\hermes.exe",
            r"~\.hermes\hermes-agent\venv\Scripts\hermes.exe",
            r"~\.hermes\hermes-agent\.venv\Scripts\hermes.exe",
        ],
        "appNames": ["Hermes"],
        "headless": True,
        "priorityByDomain": {"research": 100, "writing": 100, "coding": 72, "automation": 90},
        "summary": "Full local AI agent with web/files/tools, persistent sessions, and quiet headless execution.",
    },
    {
        "id": "antigravity",
        "label": "Antigravity IDE",
        "aliases": ["agy", "antigravity", "antigravity ide"],
        "domains": ["coding"],
        "cliNames": ["agy", "antigravity"],
        "extraPaths": [
            r"%LOCALAPPDATA%\Programs\Antigravity IDE\Antigravity IDE.exe",
            r"%LOCALAPPDATA%\Programs\Antigravity IDE\Antigravity.exe",
            r"%LOCALAPPDATA%\Programs\Antigravity IDE\bin\agy.cmd",
        ],
        "appNames": ["Antigravity IDE", "Antigravity"],
        "headless": False,
        "priorityByDomain": {"coding": 96},
        "summary": "Primary AI IDE workspace installed on this PC.",
    },
    {
        "id": "claude",
        "label": "Claude Code / Claude",
        "aliases": ["claude", "claude code", "claude-code"],
        "domains": ["coding", "research", "writing"],
        "cliNames": ["claude", "claude.ps1", "claude.cmd"],
        "extraPaths": [r"%APPDATA%\npm\claude.ps1", r"%APPDATA%\npm\claude.cmd"],
        "appNames": ["Claude"],
        "webUrl": "https://claude.ai",
        "headless": True,
        "priorityByDomain": {"coding": 94, "research": 76, "writing": 82},
        "summary": "Claude Code CLI for repo edits/terminal & Claude Desktop app.",
    },
    {
        "id": "opencode",
        "label": "OpenCode",
        "aliases": ["opencode", "open code"],
        "domains": ["coding"],
        "cliNames": ["opencode.cmd", "opencode", "opencode.ps1"],
        "extraPaths": [
            r"%APPDATA%\npm\opencode.cmd",
            r"%APPDATA%\npm\opencode.ps1",
            r"%LOCALAPPDATA%\Programs\ai.opencode.desktop\OpenCode.exe",
        ],
        "appNames": ["OpenCode"],
        "headless": True,
        "priorityByDomain": {"coding": 88},
        "summary": "OpenCode CLI (`opencode run`) and OpenCode Desktop app.",
    },
    {
        "id": "codex",
        "label": "Muse (Codex)",
        "aliases": ["codex", "gpt codex", "codex cli", "muse"],
        "domains": ["coding", "research", "writing"],
        "cliNames": ["codex.cmd", "codex", "codex.exe", "codex.ps1"],
        "extraPaths": [
            r"%APPDATA%\npm\codex.cmd",
            r"%APPDATA%\npm\codex.ps1",
            r"~\.local\bin\codex.exe",
        ],
        "appNames": ["Codex"],
        "headless": True,
        "priorityByDomain": {"coding": 92, "research": 70, "writing": 75},
        "summary": "Codex CLI via ChatGPT subscription auth (`codex exec`) — no API key needed when logged in. Falls back to OPENAI_API_KEY auth if configured.",
    },
    {
        "id": "cursor",
        "label": "Cursor",
        "aliases": ["cursor"],
        "domains": ["coding"],
        "cliNames": ["cursor", "cursor.cmd"],
        "extraPaths": [r"%LOCALAPPDATA%\Programs\cursor\resources\app\bin\cursor.cmd"],
        "appNames": ["Cursor"],
        "headless": False,
        "priorityByDomain": {"coding": 84},
        "summary": "Cursor AI code editor.",
    },
    {
        "id": "vscode",
        "label": "Visual Studio Code",
        "aliases": ["vscode", "vs code", "code"],
        "domains": ["coding"],
        "cliNames": ["code", "code.cmd"],
        "extraPaths": [r"%LOCALAPPDATA%\Programs\Microsoft VS Code\bin\code.cmd"],
        "appNames": ["Visual Studio Code"],
        "headless": False,
        "priorityByDomain": {"coding": 78},
        "summary": "VS Code editor.",
    },
    {
        "id": "chatgpt",
        "label": "ChatGPT",
        "aliases": ["chatgpt", "gpt"],
        "domains": ["research", "writing", "coding"],
        "cliNames": [],
        "extraPaths": [],
        "appNames": ["ChatGPT"],
        "webUrl": "https://chatgpt.com",
        "headless": False,
        "priorityByDomain": {"research": 74, "writing": 80, "coding": 70},
        "summary": "ChatGPT Desktop / web assistant.",
    },
    {
        "id": "gemini",
        "label": "Gemini",
        "aliases": ["gemini"],
        "domains": ["research", "writing"],
        "cliNames": ["gemini"],
        "extraPaths": [],
        "appNames": ["Gemini"],
        "webUrl": "https://gemini.google.com",
        "headless": False,
        "priorityByDomain": {"research": 72, "writing": 75},
        "summary": "Google Gemini app / web.",
    },
    {
        "id": "grok",
        "label": "Grok Build",
        "aliases": ["grok", "grok build"],
        "domains": ["research", "writing", "coding"],
        "cliNames": [],
        "extraPaths": [],
        "appNames": ["Grok Build", "Grok"],
        "headless": False,
        "priorityByDomain": {"research": 66, "writing": 68, "coding": 66},
        "summary": "Grok Build desktop app.",
    },
    {
        "id": "obs",
        "label": "OBS Studio",
        "aliases": ["obs", "obs studio", "recording"],
        "domains": ["creator"],
        "cliNames": [],
        "extraPaths": [],
        "appNames": ["OBS Studio"],
        "headless": False,
        "priorityByDomain": {"creator": 95},
        "summary": "Screen recording and streaming studio.",
    },
    {
        "id": "clipchamp",
        "label": "Microsoft Clipchamp",
        "aliases": ["clipchamp", "video editor"],
        "domains": ["creator"],
        "cliNames": [],
        "extraPaths": [],
        "appNames": ["Microsoft Clipchamp", "Clipchamp"],
        "headless": False,
        "priorityByDomain": {"creator": 88},
        "summary": "Video editing app.",
    },
    {
        "id": "nvidia-broadcast",
        "label": "NVIDIA Broadcast",
        "aliases": ["nvidia broadcast", "broadcast"],
        "domains": ["creator"],
        "cliNames": [],
        "extraPaths": [],
        "appNames": ["NVIDIA Broadcast"],
        "headless": False,
        "priorityByDomain": {"creator": 82},
        "summary": "AI mic noise removal & camera enhancer.",
    },
    {
        "id": "discord",
        "label": "Discord",
        "aliases": ["discord"],
        "domains": ["comms"],
        "cliNames": [],
        "extraPaths": [],
        "appNames": ["Discord"],
        "headless": False,
        "priorityByDomain": {"comms": 92},
        "summary": "Voice channels and Discord DMs/servers.",
    },
    {
        "id": "unigram",
        "label": "Unigram (Telegram)",
        "aliases": ["unigram", "telegram"],
        "domains": ["comms"],
        "cliNames": [],
        "extraPaths": [],
        "appNames": ["Unigram"],
        "headless": False,
        "priorityByDomain": {"comms": 88},
        "summary": "Telegram desktop client.",
    },
    {
        "id": "phone-link",
        "label": "Phone Link",
        "aliases": ["phone link", "sms", "phone"],
        "domains": ["comms"],
        "cliNames": [],
        "extraPaths": [],
        "appNames": ["Phone Link"],
        "headless": False,
        "priorityByDomain": {"comms": 80},
        "summary": "Calls, SMS, and mobile notifications.",
    },
    {
        "id": "armoury-crate",
        "label": "Armoury Crate",
        "aliases": ["armoury crate", "performance", "fan"],
        "domains": ["system", "gaming"],
        "cliNames": [],
        "extraPaths": [],
        "appNames": ["Armoury Crate"],
        "headless": False,
        "priorityByDomain": {"system": 86, "gaming": 90},
        "summary": "ASUS performance profiles, fans, and system tuning.",
    },
    {
        "id": "lossless-scaling",
        "label": "Lossless Scaling",
        "aliases": ["lossless scaling", "frame gen", "scaling"],
        "domains": ["gaming"],
        "cliNames": [],
        "extraPaths": [],
        "appNames": ["Lossless Scaling"],
        "headless": False,
        "priorityByDomain": {"gaming": 84},
        "summary": "Frame generation and upscaling utility.",
    },
    {
        "id": "steam",
        "label": "Steam",
        "aliases": ["steam", "games"],
        "domains": ["gaming"],
        "cliNames": [],
        "extraPaths": [],
        "appNames": ["Steam"],
        "headless": False,
        "priorityByDomain": {"gaming": 92},
        "summary": "Steam games library & launcher.",
    },
]


def infer_task_type(intent: str, explicit_type: str = "auto") -> str:
    clean = (explicit_type or "auto").strip().lower()
    if clean and clean != "auto":
        if clean in ("write", "writer", "docs", "report", "summary"):
            return "writing"
        if clean in ("dev", "code", "ide", "debug"):
            return "coding"
        if clean in ("video", "record", "edit", "media", "youtube"):
            return "creator"
        if clean in ("chat", "message", "call", "social"):
            return "comms"
        return clean

    text = (intent or "").lower()
    if any(k in text for k in ("research", "write", "writing", "article", "essay", "blog", "script", "report", "compare", "deep dive", "padho", "likho", "summary", "hermes")):
        return "research"
    if any(k in text for k in ("code", "coding", "agy", "antigravity", "claude", "opencode", "cursor", "vscode", "bug", "repo", "fix", "build", "debug", "refactor", "programming")):
        return "coding"
    if any(k in text for k in ("obs", "record", "clipchamp", "video edit", "youtube studio", "broadcast", "mic setup", "stream")):
        return "creator"
    if any(k in text for k in ("discord", "telegram", "unigram", "whatsapp", "message", "email", "dm", "voice channel")):
        return "comms"
    if any(k in text for k in ("game", "gaming", "fps", "steam", "lossless", "armoury", "cpu", "ram", "slow")):
        return "gaming" if any(g in text for g in ("game", "gaming", "fps", "steam", "lossless")) else "system"
    return "research"


def resolve_agent_spec(agent_query: str) -> Optional[Dict[str, Any]]:
    q = (agent_query or "").strip().lower()
    if not q or q == "auto":
        return None
    for spec in AGENT_CATALOG:
        if spec["id"] == q or q in spec.get("aliases", []):
            return spec
    for spec in AGENT_CATALOG:
        if q in spec["label"].lower() or any(q in a for a in spec.get("aliases", [])):
            return spec
    return None


def _list_hermes_sessions(hermes_exe: Optional[str]) -> List[str]:
    if not hermes_exe:
        return []
    try:
        proc = subprocess.run(
            _wrap_cli_cmd(hermes_exe, ["sessions", "list"]),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=6,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        lines = [_strip_ansi(ln) for ln in (proc.stdout or "").splitlines() if _strip_ansi(ln)]
        return lines[:10]
    except Exception:
        return []


def discover_pc_agents(
    intent: str = "",
    task_type: str = "auto",
    include_windows: bool = True,
    include_sessions: bool = True,
    open_windows: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Scan installed CLI agents, desktop apps, running windows, and recommend best agent per domain."""
    domain = infer_task_type(intent, task_type)
    start_apps = _get_start_apps()
    win_titles: List[str] = []
    if include_windows and open_windows:
        win_titles = [str(w.get("title", "")).strip() for w in open_windows if w.get("title")]

    discovered: List[Dict[str, Any]] = []
    hermes_exe: Optional[str] = None

    for spec in AGENT_CATALOG:
        cli_path = _find_cli(spec.get("cliNames", []), spec.get("extraPaths", []))
        app_match = _match_start_app(spec.get("appNames", []), start_apps)
        if spec["id"] == "hermes" and cli_path:
            hermes_exe = cli_path

        running_matches = [
            t
            for t in win_titles
            if any(term.lower() in t.lower() for term in ([spec["label"], *spec.get("appNames", [])]))
        ]
        installed = bool(cli_path or app_match)
        score = spec.get("priorityByDomain", {}).get(domain, 0)
        if not score and domain in ("research", "writing"):
            score = spec.get("priorityByDomain", {}).get("research", 0) or spec.get("priorityByDomain", {}).get("writing", 0)

        entry: Dict[str, Any] = {
            "id": spec["id"],
            "label": spec["label"],
            "domains": spec["domains"],
            "installed": installed,
            "cliPath": cli_path,
            "appName": app_match[0] if app_match else None,
            "appId": app_match[1] if app_match else None,
            "webUrl": spec.get("webUrl"),
            "headlessCapable": bool(spec.get("headless") and cli_path),
            "currentlyOpen": bool(running_matches),
            "openWindows": running_matches[:3],
            "domainScore": score,
            "summary": spec["summary"],
        }
        if installed or spec.get("webUrl"):
            discovered.append(entry)

    candidates = [
        d for d in discovered if d["installed"] and (domain in d["domains"] or d["domainScore"] > 0)
    ]
    candidates.sort(key=lambda item: (item["domainScore"], int(item["headlessCapable"]), int(item["currentlyOpen"])), reverse=True)

    hermes_info = next((d for d in discovered if d["id"] == "hermes" and d["cliPath"]), None)
    hermes_candidates = [
        os.path.expandvars(r"%LOCALAPPDATA%\hermes"),
        os.path.expanduser("~/.hermes"),
    ]
    hermes_home_dir = next((p for p in hermes_candidates if p and os.path.isdir(p)), "")
    hermes_home_exists = bool(hermes_home_dir)
    hermes_agent_dir = (
        os.path.join(hermes_home_dir, "hermes-agent")
        if hermes_home_dir and os.path.isdir(os.path.join(hermes_home_dir, "hermes-agent"))
        else ""
    )
    hermes_sessions = _list_hermes_sessions(hermes_exe) if (include_sessions and hermes_exe) else []

    if domain in ("research", "writing"):
        recommended = hermes_info["id"] if hermes_info else "builtin-research"
        reason = (
            "Hermes Agent is installed locally and prioritized as the best Research & Writing agent."
            if hermes_info
            else "Hermes CLI could not be located. Built-in research is available."
        )
    elif candidates:
        recommended = candidates[0]["id"]
        reason = f"Highest-ranked available tool on PC for {domain}: {candidates[0]['label']}."
    else:
        recommended = "builtin-assistant"
        reason = f"No dedicated external app matched {domain}; use Rose built-in tools."

    installed_coding = [d for d in discovered if d["installed"] and "coding" in d["domains"]]
    installed_coding.sort(key=lambda item: item["domainScore"], reverse=True)

    return {
        "ok": True,
        "taskType": domain,
        "hermesInstalled": bool(hermes_info),
        "hermesDiagnostics": {
            "cliPath": hermes_exe,
            "homeDirectoryExists": hermes_home_exists,
            "homeDirectoryPath": hermes_home_dir,
            "agentDirectoryPath": hermes_agent_dir,
            "state": "cli_found" if hermes_exe else (
                "agent_repo_found_cli_missing" if hermes_agent_dir else (
                    "folder_only_cli_unverified" if hermes_home_exists else "cli_not_found"
                )
            ),
        },
        "recommendedPrimary": recommended,
        "recommendationReason": reason,
        "recommendedForDomain": candidates[:6],
        "codingAgents": installed_coding,
        "hermesRecentSessions": hermes_sessions,
        "allDetected": discovered,
    }


def discover_opencode_models(force: bool = False) -> List[str]:
    """List installed OpenCode CLI models via `opencode models` (cached 5 min)."""
    global _OPENCODE_MODELS_CACHE
    ts, cached = _OPENCODE_MODELS_CACHE
    now = time.monotonic()
    if not force and cached and (now - ts) < 300.0:
        return list(cached)
    cli = _find_cli(["opencode.cmd", "opencode", "opencode.ps1"], [r"%APPDATA%\npm\opencode.cmd", r"%APPDATA%\npm\opencode.ps1"])
    if not cli or cli.lower().endswith("opencode.exe"):
        return list(cached)
    try:
        proc = subprocess.run(
            _wrap_cli_cmd(cli, ["models"]),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
        lines = [ln.strip() for ln in _strip_ansi(proc.stdout or "").splitlines() if "/" in ln and " " not in ln.strip()]
        if lines:
            _OPENCODE_MODELS_CACHE = (now, lines)
            return lines
    except Exception:
        pass
    return list(cached)


def discover_codex_info() -> Dict[str, Any]:
    """Return local Codex CLI availability, ChatGPT auth status, and cached model slugs."""
    cli = _find_cli(["codex.cmd", "codex", "codex.exe", "codex.ps1"], [r"%APPDATA%\npm\codex.cmd", r"%APPDATA%\npm\codex.ps1", r"~\.local\bin\codex.exe"])
    codex_dir = os.path.expanduser("~/.codex")
    auth_file = os.path.join(codex_dir, "auth.json")
    has_auth = os.path.isfile(auth_file)
    models: List[str] = []
    cache_file = os.path.join(codex_dir, "models_cache.json")
    if os.path.isfile(cache_file):
        try:
            with open(cache_file, "r", encoding="utf-8", errors="replace") as f:
                data = json.load(f)
            for item in data.get("models") or []:
                if isinstance(item, dict) and item.get("slug"):
                    slug = str(item["slug"]).strip()
                    if slug and slug not in models:
                        models.append(slug)
        except Exception:
            pass
    default_model = ""
    cfg_file = os.path.join(codex_dir, "config.toml")
    if os.path.isfile(cfg_file):
        try:
            with open(cfg_file, "r", encoding="utf-8", errors="replace") as f:
                for line in f:
                    m = re.match(r'^\s*model\s*=\s*"([^"]+)"', line)
                    if m:
                        default_model = m.group(1).strip()
                        break
        except Exception:
            pass
    return {
        "cliFound": bool(cli),
        "cliPath": cli,
        "authFound": has_auth,
        "defaultModel": default_model or (models[0] if models else ""),
        "models": models[:25],
    }


def _run_headless_cli(cmd: List[str], working_dir: str = "", timeout: int = 120) -> Dict[str, Any]:
    cwd = os.path.expanduser(working_dir.strip()) if working_dir.strip() else None
    if cwd and not os.path.isdir(cwd):
        cwd = None
    try:
        proc = subprocess.run(
            cmd,
            cwd=cwd,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        stdout = _strip_ansi(proc.stdout or "")
        stderr = _strip_ansi(proc.stderr or "")
        return {
            "ok": proc.returncode == 0,
            "exitCode": proc.returncode,
            "output": stdout[:12000],
            "stderr": stderr[:2000],
            "cwd": cwd or os.getcwd(),
        }
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": f"Agent timed out after {timeout}s."}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def call_pc_agent(
    agent: str = "auto",
    task_type: str = "auto",
    prompt: str = "",
    mode: str = "auto",
    session: str = "",
    working_dir: str = "",
    model: Optional[str] = None,
    open_windows: Optional[List[Dict[str, Any]]] = None,
    app_launcher: Optional[Callable[[str], Dict[str, Any]]] = None,
    browser_opener: Optional[Callable[[str], Dict[str, Any]]] = None,
    research_fallback: Optional[Callable[[str], Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Route a task or coding session to the best installed agent (Hermes preferred for research/writing)."""
    discovery = discover_pc_agents(
        intent=prompt,
        task_type=task_type,
        include_windows=True,
        include_sessions=not bool(prompt.strip()),
        open_windows=open_windows,
    )
    domain = discovery["taskType"]
    clean_prompt = (prompt or "").strip()
    clean_session = (session or "").strip()
    clean_mode = (mode or "auto").strip().lower()
    clean_dir = (working_dir or "").strip()

    chosen_spec = resolve_agent_spec(agent)
    chosen_id = chosen_spec["id"] if chosen_spec else "auto"

    # Auto-selection logic: Hermes first for research & writing if installed; else fallback cleanly.
    if chosen_id == "auto":
        if domain in ("research", "writing"):
            if discovery["hermesInstalled"]:
                chosen_id = "hermes"
                chosen_spec = resolve_agent_spec("hermes")
            else:
                if clean_prompt and research_fallback is not None:
                    fb = research_fallback(clean_prompt)
                    return {
                        "ok": bool(fb.get("ok", True)),
                        "selectedAgent": "builtin-research",
                        "hermesInstalled": False,
                        "taskType": domain,
                        "fallbackUsed": True,
                        "result": fb,
                    }
                return {
                    "ok": True,
                    "selectedAgent": "builtin-research",
                    "hermesInstalled": False,
                    "taskType": domain,
                    "fallbackUsed": True,
                    "discovery": discovery,
                    "note": "Hermes is not installed; use research_brief / web_search / Mercury as default.",
                }
        else:
            recs = discovery.get("recommendedForDomain") or []
            if not recs:
                return {
                    "ok": False,
                    "error": f"No installed specialized agent found for {domain}.",
                    "discovery": discovery,
                }
            chosen_id = recs[0]["id"]
            chosen_spec = resolve_agent_spec(chosen_id)

    entry = next((d for d in discovery["allDetected"] if d["id"] == chosen_id), None)
    if entry is None:
        if app_launcher is not None and agent.strip():
            return app_launcher(agent.strip())
        return {"ok": False, "error": f"Agent '{agent}' not found.", "discovery": discovery}

    # --- 1. HERMES AGENT ---
    if chosen_id == "hermes":
        hermes_exe = entry.get("cliPath")
        if not hermes_exe:
            if domain in ("research", "writing") and clean_prompt and research_fallback is not None:
                fb = research_fallback(clean_prompt)
                return {
                    "ok": bool(fb.get("ok", True)),
                    "selectedAgent": "builtin-research",
                    "hermesInstalled": False,
                    "fallbackUsed": True,
                    "result": fb,
                }
            return {"ok": False, "error": "Hermes CLI (`hermes.exe`) is not installed on this PC.", "discovery": discovery}

        if clean_mode == "interactive" or not clean_prompt:
            args = ["--tui"]
            if clean_dir and os.path.isdir(os.path.expanduser(clean_dir)):
                args.extend(["--in", os.path.expanduser(clean_dir)])
            if clean_session.lower() in ("latest", "continue", "last"):
                args.extend(["--resume", "latest"])
            elif clean_session and clean_session.lower() != "new":
                args.extend(["-c", clean_session])
            try:
                subprocess.Popen(
                    _wrap_cli_cmd(hermes_exe, args),
                    creationflags=subprocess.CREATE_NEW_CONSOLE if hasattr(subprocess, "CREATE_NEW_CONSOLE") else 0,
                )
                return {
                    "ok": True,
                    "selectedAgent": "hermes",
                    "mode": "interactive",
                    "launched": True,
                    "session": clean_session or "default",
                    "recentSessions": discovery.get("hermesRecentSessions", []),
                }
            except Exception as e:
                return {"ok": False, "selectedAgent": "hermes", "error": str(e)}

        args = ["chat", "-Q", "--oneshot", "--accept-hooks"]
        if clean_dir and os.path.isdir(os.path.expanduser(clean_dir)):
            args.extend(["--in", os.path.expanduser(clean_dir)])
        if clean_session.lower() in ("latest", "continue", "last"):
            args.extend(["--resume", "latest"])
        elif clean_session and clean_session.lower() != "new":
            args.extend(["-c", clean_session, "--create-if-missing"])
        args.extend(["-q", clean_prompt])

        run_res = _run_headless_cli(_wrap_cli_cmd(hermes_exe, args), working_dir=clean_dir, timeout=120)
        return {
            **run_res,
            "selectedAgent": "hermes",
            "mode": "headless",
            "taskType": domain,
            "session": clean_session or "oneshot",
        }

    # --- 2. CLAUDE CODE CLI / DESKTOP ---
    if chosen_id == "claude":
        claude_cli = entry.get("cliPath")
        if clean_prompt and clean_mode != "interactive" and claude_cli:
            args = ["-p", clean_prompt]
            if clean_session.lower() in ("latest", "continue", "last"):
                args.append("--continue")
            elif clean_session and clean_session.lower() != "new":
                args.extend(["--resume", clean_session])
            run_res = _run_headless_cli(_wrap_cli_cmd(claude_cli, args), working_dir=clean_dir, timeout=120)
            return {
                **run_res,
                "selectedAgent": "claude",
                "mode": "headless",
                "taskType": domain,
                "session": clean_session or "default",
            }
        if entry.get("appName") and app_launcher is not None and (not claude_cli or not clean_dir):
            res = app_launcher(entry["appName"])
            return {**res, "selectedAgent": "claude", "mode": "interactive", "availableCli": bool(claude_cli)}
        if claude_cli:
            args = []
            if clean_session.lower() in ("latest", "continue", "last"):
                args.append("--continue")
            elif clean_session and clean_session.lower() != "new":
                args.extend(["--resume", clean_session])
            cwd = os.path.expanduser(clean_dir) if clean_dir and os.path.isdir(os.path.expanduser(clean_dir)) else None
            subprocess.Popen(
                _wrap_cli_cmd(claude_cli, args),
                cwd=cwd,
                creationflags=subprocess.CREATE_NEW_CONSOLE if hasattr(subprocess, "CREATE_NEW_CONSOLE") else 0,
            )
            return {"ok": True, "selectedAgent": "claude", "mode": "interactive", "launched": True, "cwd": cwd}

    # --- 3. OPENCODE CLI / DESKTOP ---
    if chosen_id == "opencode":
        oc_cli = entry.get("cliPath")
        is_desktop_exe = bool(oc_cli and oc_cli.lower().endswith("opencode.exe"))
        if clean_prompt and clean_mode != "interactive" and oc_cli and not is_desktop_exe:
            args = ["run"]
            clean_model = str(model or "").strip()
            if clean_model and not clean_model.startswith("opencode-cli"):
                args.extend(["-m", clean_model])
            if clean_session.lower() in ("latest", "continue", "last"):
                args.append("--continue")
            elif clean_session and clean_session.lower() != "new":
                args.extend(["--session", clean_session])
            args.append(clean_prompt)
            run_res = _run_headless_cli(_wrap_cli_cmd(oc_cli, args), working_dir=clean_dir, timeout=120)
            return {
                **run_res,
                "selectedAgent": "opencode",
                "model": clean_model or "default",
                "mode": "headless",
                "taskType": domain,
                "session": clean_session or "default",
            }
        if entry.get("appName") and app_launcher is not None:
            res = app_launcher(entry["appName"])
            return {**res, "selectedAgent": "opencode", "mode": "interactive"}

    # --- 3b. Muse / Codex CLI (ChatGPT subscription auth — no API key needed) ---
    if chosen_id == "codex":
        codex_cli = entry.get("cliPath")
        if clean_prompt and clean_mode != "interactive" and codex_cli:
            out_path = ""
            try:
                with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False, encoding="utf-8") as tf:
                    out_path = tf.name
            except Exception:
                out_path = ""
            clean_model = str(model or "").strip()
            if clean_session.lower() in ("latest", "continue", "last"):
                args = ["exec", "resume", "--last"]
            elif clean_session and clean_session.lower() != "new":
                args = ["exec", "resume", clean_session]
            else:
                args = ["exec", "--skip-git-repo-check"]
            if clean_model and not clean_model.startswith("codex-cli"):
                args.extend(["-m", clean_model])
            if clean_dir and os.path.isdir(os.path.expanduser(clean_dir)):
                args.extend(["-C", os.path.expanduser(clean_dir)])
            if out_path:
                args.extend(["-o", out_path])
            args.append(clean_prompt)
            run_res = _run_headless_cli(_wrap_cli_cmd(codex_cli, args), working_dir=clean_dir, timeout=300)
            output = ""
            if out_path:
                try:
                    with open(out_path, "r", encoding="utf-8", errors="replace") as f:
                        output = f.read().strip()
                except Exception:
                    output = ""
                finally:
                    try:
                        os.unlink(out_path)
                    except Exception:
                        pass
            if output:
                run_res = {**run_res, "output": output[:12000]}
            return {
                **run_res,
                "selectedAgent": "codex",
                "model": clean_model or "default",
                "mode": "headless",
                "taskType": domain,
                "session": clean_session or "default",
            }
        if entry.get("appName") and app_launcher is not None:
            res = app_launcher(entry["appName"])
            return {**res, "selectedAgent": "codex", "mode": "interactive"}

    # --- 4. IDE / DESKTOP APPS (Antigravity, Cursor, VS Code, ChatGPT, OBS, Discord, etc.) ---
    if chosen_id in ("antigravity", "cursor", "vscode") and clean_dir and entry.get("cliPath"):
        target_dir = os.path.expanduser(clean_dir)
        if os.path.isdir(target_dir):
            try:
                subprocess.Popen(_wrap_cli_cmd(entry["cliPath"], [target_dir]))
                return {
                    "ok": True,
                    "selectedAgent": chosen_id,
                    "label": entry["label"],
                    "mode": "interactive",
                    "launched": True,
                    "workingDir": target_dir,
                }
            except Exception:
                pass

    if entry.get("appName") and app_launcher is not None:
        res = app_launcher(entry["appName"])
        return {
            **res,
            "selectedAgent": chosen_id,
            "label": entry["label"],
            "mode": "interactive",
            "note": "App opened. If you need to send a prompt inside the GUI window, read/click UI text next."
            if clean_prompt
            else "",
        }

    if entry.get("webUrl") and browser_opener is not None:
        res = browser_opener(entry["webUrl"])
        return {**res, "selectedAgent": chosen_id, "label": entry["label"], "mode": "web"}

    return {"ok": False, "error": f"{entry['label']} is not available to launch on this PC.", "discovery": discovery}
