import argparse
import asyncio
from collections import deque
from contextlib import nullcontext
from datetime import datetime
import hashlib
from http import HTTPStatus
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
import mimetypes
import os
import re
import signal
import socket
import subprocess
import sys
import threading
import tempfile
import time
import urllib.parse
import urllib.request
import uuid
import webbrowser
from typing import Any, Deque, Dict, List, Optional, Set, Tuple

import psutil
import pyautogui
from pynput import keyboard
import websockets

import src.automation.agent_caller as agent_caller
from src.core.approval import needs_approval, sanitize_args
from src.voice.audio_engine import PcAudioEngine, list_audio_devices
from src.voice.audio_owner import client_role_from_path, dashboard_clients, pick_audio_owner
from src.automation.browser_provider import BrowserProvider
from src.automation.extension_bridge import ChromeExtensionBridge
from src.memory.cron_events import (
    CRON_JOB_COMPLETED,
    classify_trigger_outcome,
    job_event_payload,
)
from src.memory.cron_scheduler import PcCronScheduler
from src.intelligence import MultiAgentCoordinator, UserIntelligenceEngine
from src.voice.gemini_live import (
    AVAILABLE_VOICES,
    DEFAULT_PC_MODELS,
    LANGUAGE_MODES,
    GeminiLivePcClient,
    PcSettings,
    fetch_live_models,
    get_env_overrides,
)
from src.voice.openai_realtime import OpenAIRealtimePcClient
from src.voice.inception_client import (
    DEFAULT_INCEPTION_MODELS,
    InceptionPcClient,
    fetch_inception_models,
)
from src.intelligence.text_providers import (
    TEXT_PROVIDER_IDS,
    TEXT_PROVIDER_PRESETS,
    OpenAICompatTextClient,
    TextProviderError,
    fallback_candidates,
    normalize_text_provider,
    resolve_text_provider,
)
from src.core.click_overlay import ClickHighlightOverlay
from src.integrations.desktop_hud import DesktopHudController, build_desktop_hud_html
from src.automation.macro_recorder import MacroRecorder
from src.automation.mcp_client import McpClientManager
from src.memory.memory_consolidator import MemoryConsolidatorAgent
from src.memory.memory_store import MemoryVectorStore
from src.automation.pc_controller import PcController
from src.integrations.telegram_bridge import TelegramRemoteBridge
from src.core.vault_manager import BlindPasswordVault, decrypt_secret_at_rest, encrypt_secret_at_rest
from src.core.vault_save_prompts import VaultSavePromptManager
from src.core.agent_link import AgentLinkService, generate_pairing_token
from src.memory.workspace_rag import WorkspaceRagIndex
from src.voice.wake_word import WakeWordDetector
from src.core.workspace_manager import (
    append_agent_log_file,
    append_cron_history_file,
    export_full_intelligence_file,
    get_workspace_paths,
    initialize_desktop_workspace,
    save_intelligence_snapshot_files,
)

from src.core.paths import AVATAR_2D_DIR, REPO_ROOT, WEB_DIST_DIR
from src.intelligence.compaction import TranscriptCompactor
from src.intelligence.hooks import HookRegistry
from src.intelligence.session_store import (
    DEFAULT_SESSION_ID,
    TextSessionStore,
    evaluate_session_reset,
)

logger = logging.getLogger(__name__)

LEGACY_SETTINGS_PATH = os.path.join(os.path.expanduser("~"), ".gema_pc", "settings.json")
LEGACY_ROSE_SETTINGS_PATH = os.path.join(os.path.expanduser("~"), ".rose_pc", "settings.json")
SETTINGS_PATH = get_workspace_paths()["settings_path"]

DEFAULT_HTTP_PORT = 8765
DEFAULT_WS_PORT = 8766
# Upper bound for any JSON request body. The execution API enforces a
# stricter 128 KiB limit of its own; every other POST route previously
# read Content-Length bytes with no cap at all.
MAX_HTTP_BODY_BYTES = 1_048_576


def _now_label() -> str:
    return datetime.now().strftime("%H:%M:%S")


def purge_session_log_entries(entries, session_id: str):
    """Dashboard chat lines that survive deleting ``session_id``.

    Entries stamped with another session stay; unstamped legacy
    entries belong to "main", so they go only when main is deleted.
    Pure helper so the delete rule is testable without a backend."""
    return [
        e
        for e in entries
        if (e.get("sessionId") or DEFAULT_SESSION_ID) != session_id
    ]


def _format_command_preview(name: str, args: Optional[Dict[str, Any]]) -> str:
    """Build a human-readable, secret-safe command/tool preview for logs and Web UI."""
    safe = sanitize_args(name, args or {})
    if name == "run_powershell":
        return str(safe.get("command") or "").strip()[:500]
    if name == "call_pc_agent":
        agent = str(safe.get("agent") or "auto").strip()
        task_type = str(safe.get("taskType") or "").strip()
        prompt = str(safe.get("prompt") or "").strip()
        head = f"{agent} ({task_type})" if task_type else agent
        return f"{head}: {prompt[:320]}" if prompt else head
    if name == "open_app":
        return str(safe.get("app") or "").strip()[:240]
    if name in ("open_url", "browser_open", "fetch_webpage"):
        return str(safe.get("url") or "").strip()[:320]
    if name in ("web_search", "research_brief"):
        return str(safe.get("query") or safe.get("topic") or "").strip()[:240]
    if name == "write_file" or name == "read_file" or name == "list_directory":
        return str(safe.get("path") or ".").strip()[:320]
    if name == "run_multi_agent":
        mode = str(safe.get("executionMode") or "auto").strip()
        goal = str(safe.get("rawRequest") or safe.get("enhancedPrompt") or "").strip()
        return f"[{mode}] {goal[:280]}"
    if name == "press_hotkey":
        keys = safe.get("keys")
        if isinstance(keys, list):
            return "+".join(str(k) for k in keys[:6])
    parts: List[str] = []
    for k, v in safe.items():
        if v in (None, "", []):
            continue
        text_v = json.dumps(v, ensure_ascii=False) if isinstance(v, (dict, list)) else str(v)
        if len(text_v) > 90:
            text_v = text_v[:87] + "..."
        parts.append(f"{k}={text_v}")
    return ", ".join(parts)[:320]


def _extract_command_output(name: str, res: Optional[Dict[str, Any]]) -> Tuple[str, str, Optional[int], str]:
    """Return (stdout, stderr, exit_code, summary) from a controller tool result."""
    if not isinstance(res, dict):
        return "", "", None, ""
    exit_raw = res.get("exitCode")
    exit_code = int(exit_raw) if isinstance(exit_raw, (int, float)) and not isinstance(exit_raw, bool) else None
    stdout = str(res.get("stdout") or "")[:4000]
    stderr = str(res.get("stderr") or "")[:2000]

    # Build rich human-readable output ("kya hua") for non-shell tools
    if not stdout:
        if name == "call_pc_agent":
            inner = res.get("result")
            if isinstance(inner, dict):
                stdout = str(inner.get("output") or inner.get("answer") or "")[:4000]
                stderr = stderr or str(inner.get("stderr") or inner.get("error") or "")[:2000]
            elif res.get("output"):
                stdout = str(res.get("output") or "")[:4000]
        elif name in ("browser_open", "open_url"):
            parts = []
            if res.get("url"):
                parts.append(f"URL: {res['url']}")
            if res.get("title"):
                parts.append(f"Title: {res['title']}")
            if res.get("mode"):
                parts.append(f"Mode: {res['mode']}")
            if res.get("observedWindow"):
                parts.append(f"Window: {res['observedWindow']}")
            if isinstance(res.get("elements"), list):
                parts.append(f"Elements: {len(res['elements'])}")
            if res.get("text"):
                parts.append(str(res["text"])[:800])
            stdout = "\n".join(parts)[:4000]
        elif name in ("browser_snapshot", "browser_get_text"):
            parts = []
            if res.get("title"):
                parts.append(f"Title: {res['title']}")
            if res.get("url"):
                parts.append(f"URL: {res['url']}")
            elems = res.get("elements")
            if isinstance(elems, list) and elems:
                lines = [
                    f"{e.get('id', '')} [{e.get('role', e.get('type', ''))}] {e.get('name', e.get('text', ''))}"
                    for e in elems[:15]
                    if isinstance(e, dict)
                ]
                if lines:
                    parts.append("Interactive elements:\n" + "\n".join(lines))
            text_val = res.get("text") or res.get("content") or res.get("snapshot")
            if text_val:
                parts.append(str(text_val)[:2500])
            stdout = "\n".join(parts)[:4000]
        elif name == "get_screen_state":
            parts = [f"Active window: {res.get('activeWindow') or '(unknown)'}"]
            if res.get("screenWidth") and res.get("screenHeight"):
                parts.append(f"Resolution: {res['screenWidth']}x{res['screenHeight']}")
            wins = res.get("openWindows")
            if isinstance(wins, list) and wins:
                parts.append("Open windows: " + ", ".join(str(w) for w in wins[:8]))
            elems = res.get("elements")
            if isinstance(elems, list):
                parts.append(f"Detected UI elements: {len(elems)}")
                sample = [
                    f"  {e.get('id', '')} ({e.get('type', '')}) {e.get('name', '')}"
                    for e in elems[:10]
                    if isinstance(e, dict) and e.get("name")
                ]
                if sample:
                    parts.extend(sample)
            stdout = "\n".join(parts)[:4000]
        elif name == "open_app":
            parts = []
            if res.get("launched"):
                parts.append(f"Launched: {res['launched']}")
            if res.get("observedWindow"):
                parts.append(f"Observed window: {res['observedWindow']}")
            if res.get("suggestions"):
                parts.append("Suggestions: " + ", ".join(str(s) for s in res["suggestions"]))
            stdout = "\n".join(parts)[:4000]
        elif name in ("web_search", "research_brief", "fetch_webpage"):
            if res.get("answer"):
                stdout = str(res["answer"])[:2500]
            elif isinstance(res.get("results"), list):
                lines = []
                for idx, item in enumerate(res["results"][:6], 1):
                    if isinstance(item, dict):
                        lines.append(f"{idx}. {item.get('title', '')} — {item.get('url', '')}")
                        if item.get("snippet"):
                            lines.append(f"   {str(item['snippet'])[:160]}")
                stdout = "\n".join(lines)[:4000]
            elif res.get("content") or res.get("text"):
                stdout = str(res.get("content") or res.get("text"))[:3000]
        elif name == "discover_pc_agents":
            parts = [f"Recommended: {res.get('recommendedPrimary', '')}"]
            hd = res.get("hermesDiagnostics")
            if isinstance(hd, dict):
                parts.append(f"Hermes: {hd.get('state')} ({hd.get('agentDirectoryPath') or hd.get('cliPath') or 'none'})")
            all_det = res.get("allDetected")
            if isinstance(all_det, list):
                names = [f"{a.get('id')}{'*' if a.get('currentlyOpen') else ''}" for a in all_det if isinstance(a, dict) and a.get("installed")]
                if names:
                    parts.append("Installed: " + ", ".join(names))
            stdout = "\n".join(parts)[:4000]
        elif name == "read_file":
            stdout = str(res.get("content") or "")[:3500]
        elif name == "list_directory":
            entries = res.get("entries") or res.get("items")
            if isinstance(entries, list):
                stdout = "\n".join(str(x) for x in entries[:40])[:3500]
        elif name == "write_file":
            stdout = f"Path: {res.get('path', '')} | Bytes: {res.get('bytes', '')} | Verified: {res.get('verified', False)}"
        elif name in ("run_multi_agent", "get_multi_agent_status"):
            tasks = res.get("tasks") or []
            lines = [f"Run: {res.get('runId', '')} | Mode: {res.get('executionMode', res.get('mode', ''))} | Status: {res.get('status', '')}"]
            for t in tasks[:8]:
                if isinstance(t, dict):
                    lines.append(f"- {t.get('taskId', '')} [{t.get('agent', t.get('assignedAgent', ''))}/{t.get('model', t.get('assignedModel', ''))}] -> {t.get('status', '')}")
            stdout = "\n".join(lines)[:3500]
        else:
            safe_kv = []
            for k, v in res.items():
                if k in ("ok", "base64", "screenshot", "verificationNote", "verificationHint", "doNotClaimDone", "verificationRequired", "actionCompleted"):
                    continue
                if v in (None, "", [], {}):
                    continue
                txt = json.dumps(v, ensure_ascii=False, default=str) if isinstance(v, (dict, list)) else str(v)
                safe_kv.append(f"{k}: {txt[:300]}")
            stdout = "\n".join(safe_kv)[:3000]

    summary = str(
        res.get("failureReason")
        or res.get("error")
        or res.get("verificationNote")
        or res.get("message")
        or ""
    )[:320]
    if not summary:
        if res.get("ok"):
            if name == "run_powershell":
                summary = f"Exit {exit_code if exit_code is not None else 0}"
            elif res.get("observedWindow"):
                summary = f"Verified: {res['observedWindow']}"
            elif res.get("launched"):
                summary = f"Launched: {res['launched']}"
            elif res.get("activeWindow"):
                summary = f"Screen: {res['activeWindow']}"
            elif res.get("title"):
                summary = f"Page: {res['title']}"
            elif res.get("url"):
                summary = f"Opened: {res['url']}"
            elif res.get("verified"):
                summary = "Verified"
            elif stdout:
                summary = stdout.splitlines()[0][:160]
            else:
                summary = "Completed"
        else:
            summary = f"Exit {exit_code}" if exit_code is not None else "Failed"
    return stdout, stderr, exit_code, summary


_MUTATING_PS_RE = None


def _looks_like_mutating_powershell(cmd: str) -> bool:
    import re as _re
    global _MUTATING_PS_RE
    if _MUTATING_PS_RE is None:
        _MUTATING_PS_RE = _re.compile(
            r"\b(?:install|uninstall|set-|new-|remove-|copy-|move-|rename-|out-file|add-content|set-content|"
            r"mkdir|rmdir|del|rm|mv|cp|pip|npm|pnpm|uv|winget|choco|git\s+(?:clone|checkout|pull|commit|push|reset)|"
            r"reg\s+(?:add|delete)|sc\s+|schtasks|netsh|icacls|mklink)\b|(?<![<>])>(?![>=])",
            _re.IGNORECASE,
        )
    return bool(_MUTATING_PS_RE.search(cmd or ""))


_DESKTOP_CLICKS = {"click_element", "click_screen_text", "click_coordinates"}


class ClickAttempts:
    """A single user request may inspect and recover once from a missed desktop target."""
    def __init__(self):
        self.lock = threading.Lock()
        self.target = None
        self.window = None
        self.misses = 0
        self.observed = False

    def execute(self, controller, name, args):
        if name not in _DESKTOP_CLICKS and name not in {"get_screen_state", "read_screen_text"}:
            return controller.execute(name, args)
        with self.lock:
            if name not in _DESKTOP_CLICKS:
                result = controller.execute(name, args)
                if result.get("ok"):
                    self.observed = True
                return result
            key = str(args.get("query") or args.get("elementId") or "").strip().casefold()
            # An ID or coordinate fallback following a miss belongs to the unresolved target.
            if not args.get("query") and self.target is not None:
                key = self.target
            window = controller.get_foreground_window_id()
            if self.misses and self.target == key and self.window != window:
                return {"ok": False, "blocked": True, "verified": False, "doNotClaimDone": True,
                        "error": "The window containing the target lost focus.",
                        "nextStep": "Restore the original window and inspect it before retrying."}
            if self.target == key and self.misses and (not self.observed or self.misses >= 2):
                stop = self.misses >= 2
                return {"ok": False, "blocked": True, "verified": False, "doNotClaimDone": True,
                        "error": "Target still unconfirmed." if stop else "Same click already attempted.",
                        "nextStep": "Stop clicking and give one brief blocker." if stop else
                                    "Inspect the current screen once. Retry only if the target is clearly located."}
            result = controller.execute(name, args)
            if result.get("verified") is True and result.get("ok"):
                self.target, self.misses = None, 0
            else:
                self.misses = self.misses + 1 if self.target == key else 1
                self.target = key
                self.window = window
                if self.misses >= 2:
                    result["nextStep"] = "Stop clicking this target and give one brief blocker."
            self.observed = False
            return result


_UNVERIFIED_UI_TOOLS = frozenset({
    "type_text", "press_hotkey", *_DESKTOP_CLICKS,
    "browser_click", "browser_fill", "browser_press", "open_app", "open_url",
    "call_pc_agent", "vault_blind_autofill",
})


def _annotate_tool_result(name: str, args: Optional[Dict[str, Any]], res: Dict[str, Any]) -> Dict[str, Any]:
    """Attach explicit completion & verification signals so the LLM never hallucinates undone work."""
    if not isinstance(res, dict):
        return res
    if name in _DESKTOP_CLICKS and res.get("verified") is not True:
        res["verified"] = False
        res["actionCompleted"] = False
    if not res.get("ok"):
        res.setdefault("actionCompleted", False)
        res["doNotClaimDone"] = True
        res.setdefault(
            "verificationNote",
            "THIS ACTION FAILED OR DID NOT COMPLETE. Do NOT tell the user it succeeded; explain the failure or recover cleanly.",
        )
        return res
    if res.get("runningInBackground"):
        res["verified"] = False
        res["actionCompleted"] = False
        res["doNotClaimDone"] = True
        res.setdefault(
            "verificationNote",
            "Command is STILL RUNNING in background in the persistent terminal. Do NOT claim completion and do NOT kill/restart it; call run_powershell(action='status') to check progress.",
        )
        return res
    if res.get("verified") is False and name in _UNVERIFIED_UI_TOOLS:
        res["verificationRequired"] = True
        res["doNotClaimDone"] = True
        res.setdefault(
            "verificationNote",
            "Action was dispatched but NOT yet verified. Run a verification check (get_screen_state / browser_snapshot / Test-Path) before telling the user it succeeded.",
        )
    elif name == "run_powershell" and res.get("verified") is not True:
        cmd = str((args or {}).get("command") or "")
        if _looks_like_mutating_powershell(cmd):
            res["verificationRequired"] = True
            res.setdefault(
                "verificationHint",
                "PowerShell mutation ran; verify the change actually took effect (e.g. Test-Path, Get-Content, or --version) before claiming completion.",
            )
    return res


SECRET_FIELDS = ("api_key", "inception_api_key", "tavily_api_key", "openrouter_api_key", "openai_api_key", "opencode_api_key", "nvidia_api_key", "cloudflare_api_key", "zai_api_key", "custom_provider_api_key", "telegram_bot_token", "agent_link_token")
SAVED_KEY = "••••••••"


def public_settings(settings):
    data = settings.to_dict()
    for field in SECRET_FIELDS:
        # .get, not []: a settings object whose to_dict() predates a
        # SECRET_FIELDS entry must mask what exists, not KeyError the
        # whole settings response (observed live during this review).
        if data.get(field):
            data[field] = SAVED_KEY
    return data


def _encrypt_settings_secrets(data):
    """Copy of a settings dict with API keys sealed at rest (DPAPI).

    settings.json lives in the user-facing workspace (01_Config), where
    any local tool, sync client or backup could previously read the keys
    in plaintext. Values already stripped/falsy are left alone.
    """
    out = dict(data)
    for field in SECRET_FIELDS:
        value = out.get(field)
        if isinstance(value, str) and value:
            out[field] = encrypt_secret_at_rest(value)
    return out


def _decrypt_settings_secrets(data):
    """Inverse of _encrypt_settings_secrets; legacy plaintext passes through."""
    out = dict(data)
    for field in SECRET_FIELDS:
        value = out.get(field)
        if isinstance(value, str) and value:
            out[field] = decrypt_secret_at_rest(value)
    return out


def dashboard_origins(port):
    return {f"http://{host}:{p}" for host in ("localhost", "127.0.0.1")
            for p in (port, 5173)}


class RosePcBackend:
    def __init__(self, http_port: int = DEFAULT_HTTP_PORT, ws_port: int = DEFAULT_WS_PORT):
        self.http_port = http_port
        self.ws_port = ws_port
        self.workspace_info = initialize_desktop_workspace()

        self.settings = self._load_settings()
        self.discovered_models: List[str] = list(DEFAULT_PC_MODELS)
        if self.settings.model_id not in self.discovered_models:
            self.discovered_models.insert(0, self.settings.model_id)
        self.discovered_inception_models: List[str] = list(DEFAULT_INCEPTION_MODELS)
        if self.settings.inception_model_id not in self.discovered_inception_models:
            self.discovered_inception_models.insert(0, self.settings.inception_model_id)
        self.discovered_openrouter_models: List[str] = [
            "openai/gpt-5-mini",
            "openai/gpt-5",
            "openai/gpt-5-codex",
            "anthropic/claude-sonnet-4.5",
            "deepseek/deepseek-chat-v3-0324:free",
            "qwen/qwen3-coder:free",
            "google/gemini-2.5-flash",
        ]
        if self.settings.openrouter_model and self.settings.openrouter_model not in self.discovered_openrouter_models:
            self.discovered_openrouter_models.insert(0, self.settings.openrouter_model)

        self.state = "idle"  # idle, connecting, listening, speaking, acting, error
        self.status_text = "Tap arc core or press Ctrl+Alt+G to start"
        self.mic_amp = 0.0
        self.speaker_amp = 0.0
        self.muted = False
        # Dashboard wake toggle (Run 17): runtime-only, NOT a setting —
        # Settings `wake_word_enabled` is the master switch. Default
        # armed preserves today's behaviour; the toggle pauses/resumes
        # PC-mic wake listening, and the flag is what the dashboard
        # shows as Wake ON/OFF in mic mode. Before this, the toggle
        # was a per-tab flag only — in mic mode Wake OFF lied while
        # the PC mic kept listening.
        self._wake_armed = True

        self._lock = threading.RLock()
        # Goal plans started from the dashboard (POST /api/intelligence/
        # plan_goal): plan_id -> record. The plan itself runs on a daemon
        # thread; the dashboard polls get_goal_plan for the report.
        self._goal_plans: Dict[str, Dict[str, Any]] = {}
        self._goal_plans_lock = threading.Lock()
        self._notified_ma_runs: Set[str] = set()
        self._log_seq = 0
        self._logs: Deque[Dict[str, Any]] = deque(maxlen=300)
        # Dashboard chat survives restart: entries are persisted to disk
        # on append and reloaded here, so an update restart does not
        # wipe the conversation from the website (asked 11 Dec 2026).
        self._chat_log_saved_at = 0.0
        self._restore_chat_log()
        self._command_seq = 0
        self._commands: Deque[Dict[str, Any]] = deque(maxlen=120)
        self._active_in_log_id: Optional[int] = None
        self._active_out_log_id: Optional[int] = None
        self._text_history: List[Dict[str, str]] = []
        self._pending_tasks = deque()
        self._task_cancel = None
        self._new_voice_request()
        self._session_thread: Optional[threading.Thread] = None
        self._stop_after_turn = False
        self._stop_timer: Optional[threading.Timer] = None

        self._ws_loop: Optional[asyncio.AbstractEventLoop] = None
        self._ws_clients: Set[Any] = set()
        # Role per WS client: "dashboard" (a real tab with a mic) or
        # "hud" (the floating Rose widget / HUD page — no mic, never
        # owns audio). Before this, owner selection picked an
        # arbitrary client from the set, so the always-on HUD could
        # become audio owner: the dashboard then never opened its
        # browser mic and Gemini heard nothing (11 Dec report).
        self._ws_client_roles: Dict[Any, str] = {}
        self._audio_owner = None
        # Session-scoped PC-audio override (auto-resume / HUD toggle):
        # those starts must use the PC mic+speakers even when the
        # Settings toggles are off, WITHOUT flipping the persisted
        # settings — the old in-memory flip leaked into settings.json
        # on the next save (e.g. the home model picker), silently
        # switching X's input from the browser mic (AEC/NS/AGC) to
        # the raw PC mic for good. Cleared when the session stops.
        self._session_pc_audio = False
        # Mic diagnostics for "Gemini sun nahi raha" reports: frames
        # routed to Gemini vs dropped, peak level seen. Logged every
        # ~10s while live (see _note_mic_frame).
        self._mic_frames_sent = 0
        self._mic_frames_dropped = 0
        self._mic_peak_level = 0.0
        self._mic_diag_last_log = 0.0
        self._local_speaker_failed = False
        self._running = True

        _tools_getter = lambda: self.controller.get_tool_declarations() if getattr(self, "controller", None) else None
        _skills_getter = lambda: (
            self.intelligence.list_skills().get("skills", [])
            if getattr(self, "intelligence", None)
            else []
        )
        self.gemini_live_client = GeminiLivePcClient(
            tools_getter=_tools_getter,
            skills_catalog_getter=_skills_getter,
        )
        # OpenAI Realtime voice: opt-in "Testing phase" alternative.
        # Gemini Live stays the default; the active client is picked at
        # session start from settings.voice_provider (see
        # _start_session_locked) and exposed as self.live_client.
        self.openai_realtime_client = OpenAIRealtimePcClient(
            tools_getter=_tools_getter,
            skills_catalog_getter=_skills_getter,
        )
        self.live_client = self.gemini_live_client
        self.inception_client = InceptionPcClient()
        # Multi-provider text brain (Gemini / NVIDIA / OpenRouter /
        # Cloudflare / Z.ai / Custom in OpenAI, Anthropic or Gemini
        # format). Mercury keeps its own client above so the default
        # path is byte-for-byte the old behaviour; voice provider choice
        # (Gemini Live default / OpenAI Realtime testing) is separate.
        self.text_provider_client = OpenAICompatTextClient()
        self.memory_store = MemoryVectorStore(
            api_key_getter=lambda: self.settings.api_key,
            # Run 86: cron CRUD events (created / updated / deleted) go
            # to hooks fire-and-forget — a slow hook can never delay a
            # dashboard or agent-tool call, same as the scheduler's
            # outcome events (Run 85). The lambda only runs on a
            # mutation, long after boot, so self.hooks exists by then.
            on_event=lambda event, payload: self._dispatch_hook(
                event, payload, background=True
            ),
        )
        self.audio_engine = PcAudioEngine(
            on_mic_chunk=self._on_engine_mic_chunk,
            on_amplitude=self._on_amplitude,
        )
        self.browser_provider = BrowserProvider(
            profile_getter=lambda: self.settings.chrome_profile,
            headed_getter=lambda: self.settings.browser_headed,
        )
        self.wake_detector = WakeWordDetector(
            threshold=self.settings.wake_word_threshold,
            mode=self.settings.wake_word_mode,
            confirm_ramp=self.settings.wake_word_confirm_ramp,
            multi_align=self.settings.wake_word_multi_align,
        )
        self.intelligence = UserIntelligenceEngine(
            self.memory_store,
            settings_getter=lambda: self.settings,
            on_update=lambda: self._broadcast({"type": "intelligence_changed"}),
            workspace_root=self.workspace_info.get("root"),
        )
        # Lifecycle hooks (Run 71, OpenClaw internal hooks): the bundled
        # hooks/ directory loads at boot; a discovery/loading fault is
        # logged and never breaks boot — a hook is an extension, not a
        # dependency. Hook file output goes to <repo>/logs (gitignored).
        self.hooks = HookRegistry(log_dir=str(REPO_ROOT / "logs"))
        try:
            self.hooks.discover()
        except Exception:
            logger.exception("Hook discovery failed at boot")
        # Context compaction (Run 72, OpenClaw session compaction): the
        # rolling checkpoint for _text_history. Created here (not lazily)
        # so get_snapshot() always has stats to report.
        self._compactor = TranscriptCompactor()
        # Session persistence (Run 73, OpenClaw session store): the text
        # session survives a restart — history + compaction checkpoint
        # are restored from disk. A missing/corrupt file just starts
        # empty; persistence never breaks boot.
        self._session_store = TextSessionStore()
        self._session_restored = False
        self._session_saved_at: Optional[float] = None
        # Multi-session (Run 76, OpenClaw sessionId model): Mercury +
        # Telegram share one *active* text session; /new, the dashboard
        # and Telegram can switch it — older sessions stay on disk.
        self._active_text_session_id = DEFAULT_SESSION_ID
        self._restore_text_session()
        self.memory_store.intelligence_engine = self.intelligence
        self.consolidator = MemoryConsolidatorAgent(
            memory_store=self.memory_store,
            workspace_root=self.workspace_info.get("root"),
            orchestrator=self.intelligence.orchestrator,
            intelligence_engine=self.intelligence,
            on_change=lambda: self._broadcast({"type": "memory_files_changed", "memoryFiles": self.consolidator.read_files()}),
        )
        self.multi_agent = MultiAgentCoordinator(
            orchestrator=self.intelligence.orchestrator,
            memory_store=self.memory_store,
            controller=None,
            settings_getter=lambda: self.settings,
            on_update=self._on_multi_agent_update,
        )
        self.vault = BlindPasswordVault(self.memory_store)
        # Browser sign-in "Save password?" prompts: credentials wait in
        # memory only until the human approves in the dashboard.
        self.vault_prompts = VaultSavePromptManager(self.vault, self._broadcast)
        # Agent Link: other agents (VPS/mobile/...) talk to Rose over
        # the Tailscale network. Off by default; when enabled it binds
        # ONLY this device's tailnet IP and every request needs the
        # pairing token. Messages run through the same text-agent path
        # as Telegram/dashboard chat — approvals included.
        self._boot_time = time.time()
        self.agent_link = AgentLinkService(
            enabled_getter=lambda: bool(getattr(self.settings, "agent_link_enabled", False)),
            token_getter=lambda: str(getattr(self.settings, "agent_link_token", "") or ""),
            hello_provider=self._agent_link_hello,
            status_provider=self._agent_link_status,
            message_handler=self._agent_link_execute,
            on_event=self._agent_link_event,
        )
        self.rag_index = WorkspaceRagIndex()
        self.click_overlay = ClickHighlightOverlay(
            enabled_getter=lambda: getattr(self.settings, "click_overlay_enabled", True),
        )
        self.mcp_manager = McpClientManager(
            on_change=lambda: self._broadcast({"type": "mcp_changed", "mcpServers": self.mcp_manager.list_servers()}),
        )
        self.extension_bridge = ChromeExtensionBridge(
            on_status_change=lambda st: self._broadcast({"type": "extension_status", "extensionBridge": st}),
        )
        self.controller = PcController(
            should_send_screenshots=lambda: self.settings.send_screenshots,
            send_video_frame=self._emit_vision_frame,
            memory_store=self.memory_store,
            tavily_key_getter=lambda: self.settings.tavily_api_key,
            gemini_key_getter=lambda: self.settings.api_key,
            on_stop_session=self._schedule_self_stop,
            confirm_sensitive=lambda: self.settings.confirm_sensitive,
            approval_level=lambda: self.settings.approval_level,
            on_progress=self._tool_progress,
            on_command_stream=self._on_command_stream,
            on_background_ps_event=self._on_background_ps_event,
            active_cmd_id_getter=lambda: getattr(self._stream_tls, "cmd_id", None),
            visible_shell=True,
            browser_provider=self.browser_provider,
            extension_bridge=self.extension_bridge,
            on_profile_change=self.set_chrome_profile,
            intelligence_engine=self.intelligence,
            multi_agent_coordinator=self.multi_agent,
            vault_manager=self.vault,
            mcp_manager=self.mcp_manager,
            click_overlay=self.click_overlay,
            rag_index=self.rag_index,
        )
        self.multi_agent.controller = self.controller
        self.macro_recorder = MacroRecorder(
            controller=self.controller,
            on_change=lambda: self._broadcast({"type": "macros_changed", "macros": self.macro_recorder.list_macros()}),
        )
        self.desktop_hud = DesktopHudController(
            http_port=self.http_port,
            ws_port=self.ws_port,
            on_toggle_live=self.toggle_voice_from_hud,
            on_toggle_mute=self.toggle_mute,
            on_ask=self.send_text,
        )
        self.telegram_bridge = TelegramRemoteBridge(
            token_getter=lambda: self.settings.telegram_bot_token,
            enabled_getter=lambda: bool(self.settings.telegram_enabled),
            allowed_chat_ids_getter=lambda: self.settings.telegram_allowed_chat_ids,
            on_prompt=self._telegram_execute_prompt,
            on_status=self._telegram_status_summary,
            on_screenshot=self._telegram_screenshot_bytes,
            on_battle=self._telegram_execute_battle,
            on_session_command=self._telegram_session_command,
            on_log=lambda who, msg: self._append_log(who, msg, kind="chat"),
        )
        self.cron_scheduler = PcCronScheduler(
            store=self.memory_store,
            on_trigger=self._on_cron_triggered,
            on_permanent_failure=self._on_cron_permanent_failure,
            # Run 85: cron lifecycle events (triggered / skipped / retry
            # / failed) go to hooks fire-and-forget — a slow hook can
            # never delay the poll thread, same as message:replied.
            on_event=lambda event, payload: self._dispatch_hook(
                event, payload, background=True
            ),
            # Run 91: a queued manual run finishes on the scheduler's
            # worker thread, not on the HTTP handler — so the dashboard
            # refresh (last-run / enabled state) is broadcast from
            # here, when the run actually fired, exactly as the old
            # synchronous POST handler did when the run returned.
            on_manual_run_finished=lambda record: (
                self._broadcast({"type": "data_changed"})
                if (record.get("result") or {}).get("ran")
                else None
            ),
        )
        # Run 89: the agent tool run_reminder fires a job through this
        # scheduler — the controller is built before it (above), so the
        # reference is attached here, not at construction.
        self.controller.cron_scheduler = self.cron_scheduler
        self.controller.self_config_bridge = {
            "get_config": self.get_self_config_snapshot,
            "apply_settings": self.apply_self_config_updates,
            "consolidator": self.consolidator,
            "on_skills_changed": lambda: self._broadcast(
                {"type": "skills_changed", "skills": self.intelligence.list_skills()}
            ),
        }
        self._wire_client()
        threading.Thread(
            target=lambda: self._sync_external_sessions_bg(),
            daemon=True,
            name="RoseExtSessionsSync",
        ).start()
        try:
            save_intelligence_snapshot_files(self.intelligence.get_overview(), root=self.workspace_info["root"])
        except Exception:
            pass
        self._append_log(
            "System",
            f"Rose Workspace active at {self.workspace_info['root']} (all DB, configs & files saved here).",
            kind="system",
        )

    def _sync_external_sessions_bg(self) -> None:
        try:
            self.intelligence.projects.discover_external_sessions(sync_into_db=True)
            save_intelligence_snapshot_files(self.intelligence.get_overview(), root=self.workspace_info["root"])
        except Exception:
            pass

    def _load_settings(self) -> PcSettings:
        base = PcSettings()
        settings_path = get_workspace_paths()["settings_path"]
        try:
            if not os.path.isfile(settings_path):
                for legacy in (LEGACY_ROSE_SETTINGS_PATH, LEGACY_SETTINGS_PATH):
                    if os.path.isfile(legacy):
                        os.makedirs(os.path.dirname(settings_path), exist_ok=True)
                        with open(legacy, "r", encoding="utf-8") as src, open(settings_path, "w", encoding="utf-8") as dst:
                            dst.write(src.read())
                        break
            if os.path.isfile(settings_path):
                with open(settings_path, "r", encoding="utf-8") as f:
                    base = PcSettings.from_dict(_decrypt_settings_secrets(json.load(f)))
        except Exception:
            pass
        return base.with_env_overrides()

    def _refresh_env_settings(self) -> None:
        with self._lock:
            self.settings = self.settings.with_env_overrides()

    def save_settings(self, updated: PcSettings) -> None:
        settings_path = get_workspace_paths()["settings_path"]
        folder = os.path.dirname(settings_path)
        os.makedirs(folder, exist_ok=True)
        data = updated.to_dict()
        for field in SECRET_FIELDS:
            if field in get_env_overrides():
                data.pop(field, None)
        # Seal any remaining API keys before they touch disk (see
        # _encrypt_settings_secrets); env-sourced keys were popped above.
        data = _encrypt_settings_secrets(data)
        temp_name = None
        try:
            with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=folder, delete=False) as f:
                temp_name = f.name
                json.dump(data, f, indent=2)
            os.replace(temp_name, settings_path)
        finally:
            if temp_name and os.path.exists(temp_name):
                os.unlink(temp_name)
        effective = updated.with_env_overrides()
        profile_changed = False
        with self._lock:
            prev = self.settings
            profile_changed = (
                prev.chrome_profile != effective.chrome_profile
                or bool(prev.browser_headed) != bool(effective.browser_headed)
            )
            self.settings = effective
            if not prev.wake_word_enabled and effective.wake_word_enabled:
                # Re-enabling the wake word in Settings re-arms the
                # dashboard toggle too: the toggle is a pause, Settings
                # is the master switch — otherwise the toggle would
                # read OFF right after the user turned wake listening
                # back on.
                self._wake_armed = True
            self.wake_detector.threshold = max(0.15, min(0.95, float(effective.wake_word_threshold)))
            self.wake_detector.mode = effective.wake_word_mode
            self.wake_detector.confirm_ramp = max(0.0, min(0.9, float(effective.wake_word_confirm_ramp)))
            # Live-toggle: creates/primes the offset pipeline mid-stream
            # (or drops it) without a restart.
            self.wake_detector.set_multi_align(bool(effective.wake_word_multi_align))
            if effective.model_id and effective.model_id not in self.discovered_models:
                self.discovered_models.insert(0, effective.model_id)
            if (
                effective.inception_model_id
                and effective.inception_model_id not in self.discovered_inception_models
            ):
                self.discovered_inception_models.insert(0, effective.inception_model_id)
        if (
            prev.local_speaker_playback != effective.local_speaker_playback
            or prev.local_mic_input != effective.local_mic_input
            or prev.wake_word_enabled != effective.wake_word_enabled
        ):
            self._local_speaker_failed = False
            # Takes effect without a restart if a session is live;
            # while idle it applies at the next session start. The
            # engine restarts in the mode the new settings ask for —
            # a plain start() would no-op while the output-only engine
            # is already running, so stop first. Turning the speakers
            # off cuts the queued tail; the state broadcast below
            # tells the dashboard to resume browser playback.
            if self.state not in ("idle", "error"):
                self.audio_engine.stop()
                self._start_audio_engine()
            else:
                # Idle: re-arm wake listening in the mode the new
                # settings ask for — stop first so a device change
                # takes effect and turning mic mode / wake word off
                # actually closes the mic.
                self.audio_engine.stop()
                self._start_wake_listening()
        if profile_changed:
            self.browser_provider.close_all_sessions()
        self._broadcast_state()
        self._broadcast({"type": "settings", "settings": public_settings(effective)})
        try:
            self._broadcast({"type": "multi_agent_overview", "overview": self.multi_agent.get_overview()})
            self._broadcast({"type": "provider_status", "providerStatus": self.get_provider_models_status(force=False)})
            self.telegram_bridge.sync_with_settings()
            self._broadcast({"type": "telegram_status", "telegramStatus": self.telegram_bridge.status()})
        except Exception:
            pass
        # Agent Link follows its toggle/token without a restart.
        # sync() may shell out to Tailscale — keep it off this thread.
        if getattr(self, "agent_link", None) is not None:
            threading.Thread(
                target=lambda: (
                    self.agent_link.sync(),
                    self._broadcast({"type": "agent_link_changed"}),
                ),
                daemon=True,
                name="RoseAgentLinkSync",
            ).start()

    def get_self_config_snapshot(self) -> Dict[str, Any]:
        """Return safe non-secret self-configuration overview for agent tools."""
        self._refresh_env_settings()
        env_ov = get_env_overrides()
        skills_ov = self.intelligence.list_skills()
        mcp_ov = self.mcp_manager.list_servers()
        return {
            "settings": public_settings(self.settings),
            "availableVoices": list(AVAILABLE_VOICES),
            "languageModes": list(LANGUAGE_MODES),
            "discoveredModels": list(self.discovered_models),
            "discoveredInceptionModels": list(self.discovered_inception_models),
            "envPinnedFields": sorted(k for k in env_ov.keys() if k not in SECRET_FIELDS),
            "skills": {
                "stats": skills_ov.get("stats", {}),
                "names": [s.get("name") for s in (skills_ov.get("skills") or [])],
            },
            "mcp": {
                "totalTools": mcp_ov.get("totalTools", 0),
                "servers": [
                    {
                        "id": s.get("id"),
                        "name": s.get("name"),
                        "status": s.get("status"),
                        "toolCount": s.get("toolCount", 0),
                    }
                    for s in (mcp_ov.get("servers") or [])
                ],
                "templateIds": [t.get("id") for t in (mcp_ov.get("templates") or [])],
            },
        }

    def apply_self_config_updates(self, updates: Dict[str, Any]) -> Dict[str, Any]:
        """Validate and persist safe non-secret setting updates triggered by the agent."""
        clean: Dict[str, Any] = dict(updates or {})
        if "voice_name" in clean:
            raw_v = str(clean["voice_name"] or "").strip()
            matched_v = next((v for v in AVAILABLE_VOICES if v.lower() == raw_v.lower()), None)
            if not matched_v:
                return {"ok": False, "error": f"Unsupported voice '{raw_v}'. Available: {AVAILABLE_VOICES}"}
            clean["voice_name"] = matched_v
        if "language_mode" in clean:
            raw_l = str(clean["language_mode"] or "").strip().lower()
            if raw_l in ("auto", "match", "auto (match user)"):
                clean["language_mode"] = LANGUAGE_MODES[0]
            elif raw_l == "hinglish":
                clean["language_mode"] = next((m for m in LANGUAGE_MODES if "hinglish" in m.lower()), LANGUAGE_MODES[0])
            else:
                matched_l = next((m for m in LANGUAGE_MODES if m.lower() == raw_l), None)
                if not matched_l:
                    return {"ok": False, "error": f"Unsupported languageMode '{clean['language_mode']}'. Available: {LANGUAGE_MODES}"}
                clean["language_mode"] = matched_l
        if "session_reset_mode" in clean:
            rm = str(clean["session_reset_mode"] or "").strip().lower()
            if rm not in ("manual", "daily", "idle"):
                return {"ok": False, "error": "sessionResetMode must be 'manual', 'daily', or 'idle'."}
            clean["session_reset_mode"] = rm

        merged = self.settings.to_dict()
        merged.update(clean)
        updated = PcSettings.from_dict(merged)
        self.save_settings(updated)

        env_ov = get_env_overrides()
        env_pinned = [k for k in clean.keys() if k in env_ov]
        live_reconnect = bool(
            self.live_client.is_connected
            and any(k in clean for k in ("voice_name", "model_id", "language_mode"))
        )
        note = ""
        if env_pinned:
            note = f"Fields {env_pinned} are currently overridden by .env / environment variables."
        elif live_reconnect:
            note = "Saved. Reconnect or start the next Live session for Gemini Live voice/model changes to apply."
        return {
            "ok": True,
            "verified": True,
            "updated": clean,
            "envPinned": env_pinned,
            "reconnectRequired": live_reconnect,
            "note": note,
            "appliedSettings": public_settings(self.settings),
        }

    def get_provider_models_status(self, force: bool = False) -> Dict[str, Any]:
        self._refresh_env_settings()
        oc_cli = agent_caller._find_cli(
            ["opencode.cmd", "opencode", "opencode.ps1"],
            [r"%APPDATA%\npm\opencode.cmd", r"%APPDATA%\npm\opencode.ps1", r"%LOCALAPPDATA%\Programs\ai.opencode.desktop\OpenCode.exe"],
        )
        oc_models = agent_caller.discover_opencode_models(force=force) if oc_cli else []
        if self.settings.opencode_cli_model and self.settings.opencode_cli_model not in oc_models:
            oc_models = [self.settings.opencode_cli_model, *oc_models]
        cx_info = agent_caller.discover_codex_info()
        cx_models = list(cx_info.get("models") or [])
        if self.settings.codex_cli_model and self.settings.codex_cli_model not in cx_models:
            cx_models = [self.settings.codex_cli_model, *cx_models]
        or_models = list(self.discovered_openrouter_models)
        if self.settings.openrouter_model and self.settings.openrouter_model not in or_models:
            or_models.insert(0, self.settings.openrouter_model)
        return {
            "judgeModel": self.settings.judge_model,
            "nonVoiceProvider": self.settings.non_voice_provider,
            # Multi-provider TEXT brain presets for Settings → Model & API.
            # Voice (Gemini Live default / OpenAI Realtime testing) is a
            # separate choice and never appears here.
            "voiceProvider": getattr(self.settings, "voice_provider", "gemini_live"),
            "textProviders": [
                resolve_text_provider(self.settings, pid).public_status()
                for pid in TEXT_PROVIDER_IDS
            ],
            "opencode_cli": {
                "installed": bool(oc_cli),
                "cliPath": oc_cli,
                "configuredModel": self.settings.opencode_cli_model or (oc_models[0] if oc_models else ""),
                "models": oc_models,
            },
            "codex_cli": {
                "installed": bool(cx_info.get("cliFound")),
                "cliPath": cx_info.get("cliPath"),
                "authFound": bool(cx_info.get("authFound")),
                "defaultModel": cx_info.get("defaultModel", ""),
                "configuredModel": self.settings.codex_cli_model or cx_info.get("defaultModel", ""),
                "models": cx_models,
            },
            "openrouter": {
                "hasKey": bool(self.settings.openrouter_api_key.strip()),
                "configuredModel": self.settings.openrouter_model,
                "models": or_models,
            },
            "opencode": {
                "hasKey": bool(self.settings.opencode_api_key.strip()),
                "configuredModel": self.settings.opencode_model,
                "models": [
                    m for m in dict.fromkeys([self.settings.opencode_model, "gpt-5-codex", "gpt-5-mini", "claude-sonnet-4-5"]) if m
                ],
            },
            "openai": {
                "hasKey": bool(self.settings.openai_api_key.strip()),
                "configuredModel": self.settings.openai_model,
                "models": [
                    m for m in dict.fromkeys([self.settings.openai_model, "gpt-5-mini", "gpt-5", "gpt-4.1"]) if m
                ],
            },
        }

    # -- multi-provider text brain ------------------------------------
    def _chosen_text_provider_id(self) -> str:
        """Generic-route provider chosen for non-voice chat, or "" when
        the choice is a CLI/orchestrator route (opencode_cli, codex_cli,
        opencode) that keeps its existing path."""
        return normalize_text_provider(
            getattr(self.settings, "non_voice_provider", "mercury")
        )

    def _sync_text_provider_id(self) -> str:
        """Provider for synchronous text paths (Telegram, Agent Link):
        the chosen one when it can run (or can fall back), else Mercury
        when its key exists, else "" — the caller then uses the old
        multi-agent path, exactly as when no Inception key was set."""
        chosen = self._chosen_text_provider_id() or "mercury"
        resolved = resolve_text_provider(self.settings, chosen)
        if resolved is not None and (
            not resolved.missing()
            or fallback_candidates(self.settings, chosen)
        ):
            return chosen
        if self.settings.inception_api_key.strip():
            return "mercury"
        return ""

    def _call_text_provider(self, resolved, **kwargs) -> str:
        """One provider, no fallback. Mercury goes through the original
        Inception client so the default path (and its tests/mocks) is
        unchanged; every other preset uses the generic client."""
        reasoning_effort = kwargs.pop(
            "reasoning_effort", self.settings.mercury_reasoning_effort
        )
        if resolved.id == "mercury":
            return self.inception_client.run_task(
                api_key=resolved.api_key,
                model_id=resolved.model,
                language_mode=self.settings.language_mode,
                reasoning_effort=reasoning_effort,
                **kwargs,
            )
        return self.text_provider_client.run_task(
            resolved,
            language_mode=self.settings.language_mode,
            reasoning_effort=reasoning_effort,
            **kwargs,
        )

    def _run_text_brain(self, provider_id: str, *, allow_fallback: bool = True, **kwargs):
        """Run a text task on the chosen provider; on failure fall back
        to the old defaults (Mercury, then Gemini text) WITH a visible
        notice — never a silent swap. Returns (reply, used_provider_id).

        No fallback once PC tools have already run: re-running the whole
        task on another provider would repeat real actions. The error is
        surfaced instead. Cancellation never falls back either.
        """
        chosen = resolve_text_provider(self.settings, provider_id)
        if chosen is None:
            raise TextProviderError(f"Unknown text provider '{provider_id}'.")
        try:
            return self._call_text_provider(chosen, **kwargs), chosen.id
        except InterruptedError:
            raise
        except Exception as first_error:
            if not allow_fallback or getattr(first_error, "tools_ran", False):
                raise
            candidates = fallback_candidates(self.settings, chosen.id)
            if not candidates:
                raise
            last_error: Exception = first_error
            for candidate in candidates:
                notice = (
                    f"{chosen.label} failed ({first_error}). "
                    f"Falling back to {candidate.label} ({candidate.model}) "
                    f"for this message — check Settings → Model & API."
                )
                self._append_log("System", notice, kind="system")
                self._broadcast({"type": "toast", "level": "warn", "message": notice})
                try:
                    return self._call_text_provider(candidate, **kwargs), candidate.id
                except InterruptedError:
                    raise
                except Exception as fallback_error:
                    last_error = fallback_error
                    if getattr(fallback_error, "tools_ran", False):
                        raise
            raise TextProviderError(
                f"{chosen.label} failed ({first_error}); fallback also "
                f"failed ({last_error})."
            ) from last_error

    def test_text_provider(self, body: Dict[str, Any]) -> Dict[str, Any]:
        """Settings → "Test connection": one real tiny request with the
        draft values from the form (unsaved key/model/base URL included),
        so the user learns pass/fail + reason before saving. A masked or
        blank key field means "use the saved key" — the saved key itself
        never leaves the backend."""
        self._refresh_env_settings()
        provider_id = normalize_text_provider(body.get("provider"))
        if not provider_id:
            return {"ok": False, "error": f"Unknown provider '{body.get('provider')}'."}
        preset = TEXT_PROVIDER_PRESETS[provider_id]
        draft = self.settings.to_dict()
        api_key = str(body.get("apiKey") or "").strip()
        if api_key and api_key != SAVED_KEY:
            draft[preset.key_field] = api_key
        model = str(body.get("model") or "").strip()
        if model:
            draft[preset.model_field] = model
        if provider_id == "custom":
            base_url = str(body.get("baseUrl") or "").strip()
            if base_url:
                draft["custom_provider_base_url"] = base_url
            fmt = str(body.get("format") or "").strip().lower()
            if fmt in ("openai", "anthropic", "gemini"):
                draft["custom_provider_format"] = fmt
        if provider_id == "cloudflare":
            account_id = str(body.get("accountId") or "").strip()
            if account_id:
                draft["cloudflare_account_id"] = account_id
        resolved = resolve_text_provider(PcSettings.from_dict(draft), provider_id)
        return self.text_provider_client.test_connection(resolved)

    def set_chrome_profile(self, profile_id: str) -> None:
        clean = self.browser_provider.resolve_profile(profile_id)
        updated = PcSettings.from_dict({**self.settings.to_dict(), "chrome_profile": clean})
        self.save_settings(updated)
        self._append_log("System", f"Chrome profile switched to {clean}.", kind="system")

    def start_goal_plan(self, goal: str) -> Dict[str, Any]:
        """Start a multi-step plan for a plain goal string in the background
        (Run 26 — the dashboard entry point for ``execute_goal``).

        The plan runs on a daemon thread — research and file steps can take
        seconds — and the dashboard polls :meth:`get_goal_plan` for the
        report. A bad goal fails fast with no thread started. The record
        is only ever written under ``_goal_plans_lock``.
        """
        clean = goal.strip() if isinstance(goal, str) else ""
        if not clean:
            return {"ok": False, "error": "goal must be a non-empty string"}
        plan_id = f"gp_{uuid.uuid4().hex[:10]}"
        record: Dict[str, Any] = {
            "id": plan_id,
            "goal": clean,
            "status": "running",
            "report": None,
            "error": None,
            # Run 31: live step progress (None until the planner's first
            # event — a goal that fails decomposition has no steps to show).
            "progress": None,
            "startedAt": int(time.time() * 1000),
        }
        with self._goal_plans_lock:
            self._goal_plans[plan_id] = record
            # Keep only the most recent plans — the dashboard polls the
            # latest ones; old reports would otherwise pile up forever.
            if len(self._goal_plans) > 50:
                oldest = sorted(self._goal_plans.values(), key=lambda r: r["startedAt"])[: len(self._goal_plans) - 50]
                for stale in oldest:
                    self._goal_plans.pop(stale["id"], None)

        # Live step progress (Run 31): the planner calls this once per
        # step transition. The plan thread owns the `progress` dict; every
        # update is written to the record under `_goal_plans_lock` and
        # broadcast as `goal_plan_progress`, so the panel shows each step
        # flipping pending -> running -> ok/failed without polling. The
        # callback never raises into the plan thread — a malformed event
        # or a broadcast failure is swallowed, and the plan runs on.
        progress: Dict[str, Any] = {"total": 0, "currentIndex": None, "currentStep": None, "steps": []}

        def _on_progress(event: Any) -> None:
            try:
                if not isinstance(event, dict):
                    return
                kind = event.get("event")
                snapshot: Optional[Dict[str, Any]] = None
                with self._goal_plans_lock:
                    if kind == "plan_started":
                        names = event.get("steps")
                        if not isinstance(names, list):
                            names = []
                        progress["total"] = len(names)
                        progress["currentIndex"] = None
                        progress["currentStep"] = None
                        progress["steps"] = [
                            {
                                "name": str(n),
                                "status": "pending",
                                "attempts": 0,
                                "confidence": None,
                                "latencyMs": None,
                                # Run 33: wall-clock start of the running
                                # attempt; None until the step starts.
                                "startedAtMs": None,
                            }
                            for n in names
                        ]
                    elif kind == "step_started":
                        idx = event.get("index")
                        if isinstance(idx, int) and 0 <= idx < len(progress["steps"]):
                            progress["steps"][idx]["status"] = "running"
                            progress["currentIndex"] = idx
                            progress["currentStep"] = progress["steps"][idx]["name"]
                            # Run 33: live elapsed comes from this stamp —
                            # a non-numeric value stays None, the panel
                            # treats None as "no elapsed yet" (same
                            # discipline as latencyMs above).
                            started = event.get("startedAtMs")
                            progress["steps"][idx]["startedAtMs"] = (
                                started if isinstance(started, (int, float)) else None
                            )
                    elif kind == "step_finished":
                        idx = event.get("index")
                        if isinstance(idx, int) and 0 <= idx < len(progress["steps"]):
                            step = progress["steps"][idx]
                            step["status"] = str(event.get("status") or "failed")
                            attempts = event.get("attempts")
                            step["attempts"] = attempts if isinstance(attempts, int) else step.get("attempts", 0)
                            conf = event.get("confidence")
                            step["confidence"] = conf if isinstance(conf, (int, float)) else None
                            # Run 32: per-step latency, same number the
                            # finished report stores (0.0 for a step that
                            # never ran). A non-numeric value stays None —
                            # the panel treats None as "no time yet".
                            lat = event.get("latencyMs")
                            step["latencyMs"] = lat if isinstance(lat, (int, float)) else None
                            # Run 33: the step is done — its elapsed time
                            # is now `latencyMs`; drop the start stamp so
                            # a stale start can never linger on a finished
                            # step (e.g. after a re-list).
                            step["startedAtMs"] = None
                            if event.get("usedAlternative"):
                                step["usedAlternative"] = str(event["usedAlternative"])
                            if progress.get("currentIndex") == idx:
                                progress["currentIndex"] = None
                                progress["currentStep"] = None
                    else:
                        return
                    record["progress"] = {
                        "total": progress["total"],
                        "currentIndex": progress["currentIndex"],
                        "currentStep": progress["currentStep"],
                        "steps": [dict(s) for s in progress["steps"]],
                    }
                    snapshot = record["progress"]
                try:
                    self._broadcast({"type": "goal_plan_progress", "planId": plan_id, "progress": snapshot})
                except Exception:
                    pass
            except Exception:
                pass

        def _run() -> None:
            try:
                report = self.intelligence.execute_goal(clean, on_step_progress=_on_progress)
                pending = self._pending_organise_moves(report)
                if pending:
                    # Run 27: the plan produced file moves. Production never
                    # applies them on its own — the approval gate owns the
                    # decision (roadmap #4). `full_access` is the one level
                    # that opted out of approval popups entirely, so it
                    # auto-applies (audited); every other level waits for
                    # the dashboard's approve/decline via decide_goal_plan.
                    level = getattr(getattr(self, "settings", None), "approval_level", "balanced")
                    if not needs_approval(
                        level, "apply_organise_moves", {"target": pending["target"], "moveCount": len(pending["moves"])}
                    ):
                        try:
                            outcome = self.intelligence.apply_organise_moves(pending["moves"], pending["target"])
                            with self._goal_plans_lock:
                                record["status"] = (
                                    "partially_applied" if outcome["skippedMoves"] else "applied"
                                )
                                record["report"] = report
                                record["appliedMoves"] = outcome["appliedMoves"]
                                record["skippedMoves"] = outcome["skippedMoves"]
                                record["decision"] = "auto_allowed"
                            self._audit_goal_decision(level, "auto_allowed", pending["target"], len(pending["moves"]))
                        except Exception as e:
                            # Auto-apply failed: fall back to waiting for
                            # the dashboard instead of losing the plan.
                            with self._goal_plans_lock:
                                record["status"] = "awaiting_approval"
                                record["report"] = report
                                record["pendingMoves"] = pending["moves"]
                                record["pendingTarget"] = pending["target"]
                                record["error"] = f"auto-apply failed, awaiting approval: {e}"[:300]
                    else:
                        with self._goal_plans_lock:
                            record["status"] = "awaiting_approval"
                            record["report"] = report
                            record["pendingMoves"] = pending["moves"]
                            record["pendingTarget"] = pending["target"]
                else:
                    with self._goal_plans_lock:
                        record["status"] = report.get("status") or "failed"
                        record["report"] = report
                # Run 29: attach the compact result summary so the list
                # endpoint (which strips the report) can still show what
                # a non-organise plan produced. Organise plans get None
                # here — their move list is the summary.
                with self._goal_plans_lock:
                    stored = record.get("report")
                    if isinstance(stored, dict):
                        summary = self._plan_result_summary(stored)
                        if summary is not None:
                            record["resultSummary"] = summary
            except Exception as e:
                with self._goal_plans_lock:
                    record["status"] = "failed"
                    record["error"] = str(e)[:300]
                try:
                    self._append_log("System", f"Goal plan {plan_id} failed: {e}", kind="system")
                except Exception:
                    pass
            try:
                self._broadcast({"type": "goal_plan_finished", "planId": plan_id, "status": record["status"]})
            except Exception:
                pass

        threading.Thread(target=_run, daemon=True, name=f"RoseGoalPlan-{plan_id}").start()
        return {"ok": True, "planId": plan_id, "status": "running"}

    def get_goal_plan(self, plan_id: str) -> Dict[str, Any]:
        """The stored record for a goal plan, or an error for an unknown id."""
        with self._goal_plans_lock:
            record = self._goal_plans.get(plan_id or "")
        if record is None:
            return {"ok": False, "error": f"unknown goal plan id '{plan_id}'"}
        return {"ok": True, **dict(record)}

    def list_goal_plans(self) -> Dict[str, Any]:
        """Recent goal-plan summaries for the dashboard (Run 28).

        Same records as :meth:`get_goal_plan`, newest first, but WITHOUT
        the full ``report`` — the report can hold research text and step
        results the panel never shows; the panel needs the status and the
        move lists only. Each finished non-organise plan also carries a
        compact ``resultSummary`` (Run 29) derived from its report, so
        the panel can show what the plan produced without the full text.
        The live step ``progress`` (Run 31) IS carried — it is small, and
        the panel needs it to show a running plan's steps. The full record
        (with report) is still available per plan via :meth:`get_goal_plan`.
        """
        with self._goal_plans_lock:
            records = sorted(self._goal_plans.values(), key=lambda r: r["startedAt"], reverse=True)
        plans = [{k: v for k, v in record.items() if k != "report"} for record in records]
        return {"ok": True, "plans": plans}

    @staticmethod
    def _format_bytes(size: Any) -> str:
        """Human size for a plan-summary detail line ("312 bytes", "1.2 KB")."""
        try:
            n = int(size)
        except (TypeError, ValueError):
            return ""
        if n < 0:
            return ""
        if n < 1024:
            return f"{n} byte{'s' if n != 1 else ''}"
        if n < 1024 * 1024:
            return f"{n / 1024:.1f} KB"
        if n < 1024 * 1024 * 1024:
            return f"{n / (1024 * 1024):.1f} MB"
        return f"{n / (1024 * 1024 * 1024):.1f} GB"

    @staticmethod
    def _plan_result_summary(report: Any) -> Optional[Dict[str, Any]]:
        """A compact result summary for a finished non-organise plan, or None.

        (Run 29.) The list endpoint strips the full ``report``, so the
        dashboard panel could only show a plan's status — a research
        plan's summary, a write plan's file, a download's verification
        were all invisible. This derives the one thing worth showing
        from the report's step ``results`` (keyed by step name):

        - research: ``write_summary``'s text (capped at 600 chars) + fact count
        - summarise: ``present_summary``'s text + key-point count
        - compare: ``present_comparison``'s text (capped at 600 chars) + per-side point counts
        - write: ``verify_file``'s preview + saved filename/size
        - download: ``verify_download``'s filename/size

        Organise plans return None — their move list IS the summary —
        and so do failed plans, LLM-decomposed plans with unknown step
        names, and anything malformed. Never raises: a bad report shape
        yields None, never a crash in the plan thread.
        """
        try:
            if not isinstance(report, dict):
                return None
            results = report.get("results")
            if not isinstance(results, dict):
                return None
            written = results.get("write_summary")
            if isinstance(written, dict):
                text = written.get("summary")
                if isinstance(text, str) and text.strip():
                    return {
                        "kind": "research",
                        "text": text[:600],
                        "detail": f"{written.get('factCount') or 0} facts",
                    }
            presented = results.get("present_summary")
            if isinstance(presented, dict):
                text = presented.get("summary")
                if isinstance(text, str) and text.strip():
                    return {
                        "kind": "summary",
                        "text": text[:600],
                        "detail": f"{presented.get('pointCount') or 0} key points",
                    }
            compared = results.get("present_comparison")
            if isinstance(compared, dict):
                text = compared.get("summary")
                if isinstance(text, str) and text.strip():
                    return {
                        "kind": "compare",
                        "text": text[:600],
                        "detail": f"{compared.get('sideACount') or 0} vs {compared.get('sideBCount') or 0} points",
                    }
            verified_file = results.get("verify_file")
            if isinstance(verified_file, dict) and verified_file.get("verified"):
                path = verified_file.get("path")
                if isinstance(path, str) and path:
                    preview = verified_file.get("preview")
                    size = RosePcBackend._format_bytes(verified_file.get("bytes"))
                    return {
                        "kind": "file",
                        "text": preview[:200] if isinstance(preview, str) and preview.strip() else os.path.basename(path),
                        "detail": " · ".join(p for p in (os.path.basename(path), size) if p),
                    }
            verified_dl = results.get("verify_download")
            if isinstance(verified_dl, dict) and verified_dl.get("verified"):
                path = verified_dl.get("path")
                if isinstance(path, str) and path:
                    size = RosePcBackend._format_bytes(verified_dl.get("bytes"))
                    return {
                        "kind": "download",
                        "text": os.path.basename(path),
                        "detail": " · ".join(p for p in (size, "verified") if p),
                    }
            return None
        except Exception:
            return None

    @staticmethod
    def _pending_organise_moves(report: Any) -> Optional[Dict[str, Any]]:
        """The unapplied move list from an organise plan's report, or None.

        (Run 27.) The plan report carries the ``apply_changes`` step's
        result under ``results``; a plan only has pending moves when that
        step ran, planned moves, and did NOT apply them (production
        dry-run). Research/write/download plans have no such step and
        return None.
        """
        if not isinstance(report, dict):
            return None
        results = report.get("results")
        if not isinstance(results, dict):
            return None
        applied = results.get("apply_changes") or {}
        if not isinstance(applied, dict) or applied.get("applied"):
            return None
        moves = applied.get("plannedMoves") or []
        target = applied.get("path") or ""
        if not isinstance(moves, list) or not moves or not isinstance(target, str) or not target:
            return None
        return {"moves": moves, "target": target}

    def decide_goal_plan(self, plan_id: str, approved: Any) -> Dict[str, Any]:
        """Approve or decline the pending file moves of an organise plan
        (Run 27 — the dashboard's confirm step for Run 26's dry run).

        Approve applies the exact move list the plan produced, through the
        registry's re-validating ``apply_planned_moves`` — never
        overwriting, skipping missing sources and collisions and reporting
        them. Decline moves nothing. Either way the decision is written to
        the approval audit log (roadmap #4). A plan that is not
        ``awaiting_approval`` cannot be decided (already applied, declined,
        or a non-organise plan); ``approved`` must be a real bool — a
        string like ``"false"`` would be truthy, so it is rejected, not
        coerced. The whole decision runs under ``_goal_plans_lock`` so two
        concurrent decides cannot both apply the same moves.
        """
        if not isinstance(approved, bool):
            return {"ok": False, "error": "'approved' must be true or false"}
        level = getattr(getattr(self, "settings", None), "approval_level", "balanced")
        with self._goal_plans_lock:
            record = self._goal_plans.get(plan_id or "")
            if record is None:
                return {"ok": False, "error": f"unknown goal plan id '{plan_id}'"}
            if record.get("status") != "awaiting_approval":
                return {
                    "ok": False,
                    "error": f"goal plan '{plan_id}' is not awaiting approval (status: {record.get('status')})",
                }
            moves = list(record.get("pendingMoves") or [])
            target = record.get("pendingTarget") or ""
            if approved:
                try:
                    outcome = self.intelligence.apply_organise_moves(moves, target)
                except Exception as e:
                    # Nothing was applied (the registry raises only before
                    # any move runs) — the plan stays awaiting_approval so
                    # the dashboard can retry or decline.
                    return {"ok": False, "error": f"could not apply moves: {e}"[:300]}
                record["status"] = "partially_applied" if outcome["skippedMoves"] else "applied"
                record["decision"] = "approved"
                record["appliedMoves"] = outcome["appliedMoves"]
                record["skippedMoves"] = outcome["skippedMoves"]
            else:
                record["status"] = "declined"
                record["decision"] = "declined"
            new_status = record["status"]
        self._audit_goal_decision(level, record["decision"], target, len(moves))
        try:
            self._broadcast({"type": "goal_plan_finished", "planId": plan_id, "status": new_status})
        except Exception:
            pass
        return {"ok": True, **dict(record)}

    def _audit_goal_decision(self, level: str, decision: str, target: str, move_count: int) -> None:
        """One ApprovalAudit line for a goal-plan move decision (approved /
        declined / auto_allowed). The audit must never fail the decision
        it records — a missing controller or a broken log is swallowed."""
        try:
            audit = getattr(getattr(self, "controller", None), "audit", None)
            if audit is not None:
                audit.record(
                    level,
                    "apply_organise_moves",
                    {"target": target, "moveCount": move_count},
                    decision,
                    reason=f"goal plan file moves {decision}",
                )
        except Exception:
            pass

    def _tool_progress(self, message):
        self._append_log("Action", message, kind="system")
        self._set_state("acting", message)

    def _new_voice_request(self):
        self._voice_click_attempts = ClickAttempts()
        self._voice_shell_failures = 0
        self._voice_blocker = ""

    def _wire_client(self) -> None:
        receiving_input = False

        def on_setup():
            self._set_state("listening", "Listening...")
            _voice_label = (
                f"OpenAI Realtime {self.settings.openai_realtime_model} (Testing phase)"
                if getattr(self.settings, "voice_provider", "gemini_live") == "openai_realtime"
                else self.settings.model_id
            )
            self._append_log("System", f"Connected ({_voice_label}).", kind="system")
            if self.settings.send_screenshots:
                b64 = self.controller.capture_screenshot_base64()
                if b64:
                    self.live_client.send_video_frame_threadsafe(b64)

        def on_audio(pcm24k: bytes):
            if self.state not in ("acting", "speaking"):
                self._set_state("speaking", "Rose is speaking...")
            if self._speaker_wanted() or self._local_mic_active():
                # PC speakers: no-op while the engine isn't running, so a
                # failed start degrades to browser-only audio. In PC-mic
                # mode her voice always goes to the speakers, even if
                # the speaker setting is off (Run 15) — the echo guard
                # needs her voice on the engine queue, and a browser
                # tab playing her into the same room would feed back
                # into the PC mic.
                try:
                    self.audio_engine.play_audio_chunk(pcm24k)
                except Exception:
                    # Log once — a per-chunk failure must not spam the log
                    # or (via _call_sync) fill the session log.
                    if not self._local_speaker_failed:
                        self._local_speaker_failed = True
                        self._append_log("System", "Local speaker playback failed — browser audio only.", kind="system")
            self._broadcast_bytes(pcm24k)

        def on_in_trans(text: str, finished: bool):
            nonlocal receiving_input
            if text.strip() and not receiving_input:
                self._new_voice_request()
            if finished or text.strip():
                receiving_input = not finished
            self._upsert_stream_log("You", text, "_active_in_log_id", finished, other_attr="_active_out_log_id")
            if finished and text.strip():
                self.intelligence.observe(source="voice_user", content=text.strip())
                self._record_turn("User", text.strip(), source="voice")

        def on_out_trans(text: str, finished: bool):
            self._upsert_stream_log("Rose", text, "_active_out_log_id", finished, other_attr="_active_in_log_id")
            if finished and text.strip():
                self._record_turn("Rose", text.strip(), source="voice")
                consolidator = getattr(self, "consolidator", None)
                if consolidator is not None and consolidator.pending_turn_count() >= 4:
                    self._trigger_consolidation_bg(reason="voice_turn_batch")

        def on_interrupted():
            self._reset_stream_logs()
            # Cut the local speaker queue too — otherwise the interrupted
            # turn's tail keeps playing over the new turn.
            self.audio_engine.flush_playback()
            self._broadcast({"type": "audio_flush"})
            if self.state != "acting":
                self._set_state("listening", "Listening...")

        def on_turn_complete():
            nonlocal receiving_input
            receiving_input = False
            self._reset_stream_logs()
            if self._stop_after_turn:
                self._stop_after_turn = False
                if self._stop_timer:
                    self._stop_timer.cancel()
                    self._stop_timer = None
                t = threading.Timer(0.4, self.stop_session)
                t.daemon = True
                t.start()
                return
            if self.state not in ("idle", "acting"):
                self._set_state("listening", "Listening...")

        def on_tool(name: str, args: dict):
            if self._voice_blocker:
                return {"ok": False, "blocked": True, "error": self._voice_blocker}
            self._reset_stream_logs()
            self._set_state("acting", f"Executing {name}...")
            res, cmd_preview, duration_ms, stdout, stderr, exit_code = self._run_tracked_tool("Voice", name, args)
            status = "⏳" if res.get("runningInBackground") else ("?" if res.get("ok") and res.get("doNotClaimDone") else "✓" if res.get("ok") else "✗")
            reason = ""
            cur_level = getattr(getattr(self, "settings", None), "approval_level", "balanced")
            if res.get("declined") and res.get("approval") == "declined":
                reason = res["error"]
                self._voice_blocker = reason + " Wait for a new user instruction."
            elif res.get("timedOut") and cur_level in ("ask", "balanced"):
                reason = res["error"]
                self._voice_blocker = reason + " Wait for a new user instruction."
            elif name == "run_powershell" and not res.get("ok"):
                self._voice_shell_failures += 1
                reason = res.get("failureReason") or "PowerShell command failed."
                if cur_level in ("ask", "balanced") and self._voice_shell_failures >= 2:
                    self._voice_blocker = f"Two PowerShell attempts failed. {reason} Explain the blocker and wait for the user."
            elif name == "run_powershell":
                self._voice_shell_failures = 0
            if self._voice_blocker:
                res.update(blocked=True, nextStep=self._voice_blocker)
            detail_msg = self._voice_blocker or reason
            if not detail_msg and stdout and name == "run_powershell":
                first_line = stdout.strip().splitlines()[0][:140]
                detail_msg = f"(exit {exit_code if exit_code is not None else 0}) {first_line}"
            elif not detail_msg and duration_ms is not None and name == "run_powershell":
                detail_msg = f"(exit {exit_code if exit_code is not None else 0}, {duration_ms}ms)"
            self._append_log("Action", f"{status} {name} {detail_msg}".strip(), kind="action")
            if name not in ("vault_list_sites", "vault_blind_autofill"):
                self.intelligence.observe(
                    source="voice_tool",
                    content=f"Executed tool {name}",
                    tool_name=name,
                    success=bool(res.get("ok", True)),
                    metadata={"ok": res.get("ok")},
                )
            else:
                self._broadcast({"type": "vault_changed"})
            if name in ("save_memory", "delete_memory", "create_reminder_or_cron", "delete_reminder", "delete_cron_job", "update_reminder", "run_reminder", "set_user_profile"):
                self._broadcast({"type": "data_changed"})
            if self._audio_owner is not None:
                self._set_state("listening", self._voice_blocker or "Listening...")
            return res

        def on_error(msg: str):
            self._append_log("Error", msg, kind="error")
            self._set_state("error", f"Error: {msg[:80]}")

        def on_reconnecting(attempt: int, limit: int):
            self._reset_stream_logs()
            self._broadcast({"type": "audio_flush"})
            self._set_state("connecting", f"Voice connection interrupted. Reconnecting ({attempt}/{limit})...")

        def on_disc():
            self.stop_session(preserve_error=True)

        self.live_client.on_setup_complete = on_setup
        self.live_client.on_audio_out = on_audio
        self.live_client.on_input_transcript = on_in_trans
        self.live_client.on_output_transcript = on_out_trans
        self.live_client.on_interrupted = on_interrupted
        self.live_client.on_turn_complete = on_turn_complete
        self.live_client.on_tool_call = on_tool
        self.live_client.on_error = on_error
        self.live_client.on_reconnecting = on_reconnecting
        self.live_client.on_disconnected = on_disc

    def _on_amplitude(self, mic: float, spk: float) -> None:
        self.mic_amp = float(mic)
        self.speaker_amp = float(spk)

    def _on_engine_mic_chunk(self, pcm: bytes) -> None:
        """Route one PC-mic chunk from the engine (sounddevice thread).

        Live session: the chunk feeds Gemini, exactly as before.
        Idle (PC-mic mode, wake word on): the chunk feeds the wake
        detector instead, so "Hey Rose" wakes Rose with no browser tab
        and no browser-mic permission. A trigger never starts a session
        from inside this callback thread — `_start_audio_engine`
        stops/reopens the very stream this callback runs on — so the
        trigger is handed to a short-lived thread.
        """
        if self.state not in ("idle", "error"):
            self._note_mic_frame(pcm, sent=True)
            self.live_client.send_audio_threadsafe(pcm)
            return
        if not self.settings.wake_word_enabled or not self._wake_armed or self.muted:
            return
        try:
            trig = self.wake_detector.feed_pcm16k(pcm)
        except Exception:
            return
        if trig:
            threading.Thread(
                target=self._on_wake_trigger,
                args=(trig, None),
                daemon=True,
                name="RosePcWakeTrigger",
            ).start()

    def _on_wake_trigger(self, trig, client_id=None) -> None:
        """Shared wake-trigger handling for both wake inputs (PC mic
        and browser mic): log it, tell the dashboard, start a session.
        `client_id` is the dashboard tab that owns the audio; None
        (PC-mic wake) lets `start_session` pick a connected tab, and
        fails honestly with a log line when no tab is connected.

        The arming is re-checked HERE, not just where the chunk was
        fed: the PC-mic trigger runs on a thread spawned by the audio
        callback, and the browser-mic trigger runs after an `await` —
        either way the user may have paused wake listening in the gap
        (dashboard toggle, Settings save, mute). A trigger that fires
        after the pause must not start a session, flash a wake banner,
        or log a detection. The check and the session start run under
        `self._lock`, and the two disarm paths (`set_wake_armed`,
        `save_settings`, `toggle_mute`) take the same lock, so a
        disarm can no longer slip between the check and the start.
        The backend flag only governs the PC-mic path: in browser mode
        the tab's own toggle is the control, so a browser trigger
        still starts even if the flag was left disarmed from mic mode.
        """
        word = str(trig.get("word", ""))
        score = float(trig.get("score", 0.0))
        with self._lock:
            if self.muted or not self.settings.wake_word_enabled:
                self._append_log(
                    "Wake",
                    "Wake trigger ignored — wake listening is off or muted.",
                    kind="system",
                )
                return
            if client_id is None and not self._wake_armed:
                self._append_log(
                    "Wake",
                    "Wake trigger ignored — wake listening paused (dashboard toggle).",
                    kind="system",
                )
                return
            self._append_log("Wake", f"{word} detected ({int(score * 100)}%)", kind="system")
            self._broadcast({"type": "wake_detected", "word": word, "score": score})
            self._dispatch_hook(
                "wake:detected",
                {"trigger": word, "source": "pc-mic" if client_id is None else "browser"},
            )
            res = self.start_session(client_id)
        if not res.get("ok"):
            self._append_log("Wake", f"Could not start session: {res.get('error')}", kind="system")

    def _pc_wake_active(self) -> bool:
        """True while the PC mic is open for idle wake-word listening
        — mic mode on, wake word on, state idle, input stream open.
        The dashboard uses this to keep its browser mic closed for
        wake listening (exactly one wake input), and the WS handler
        refuses browser-mic wake PCM while it is true."""
        return bool(
            self.settings.local_mic_input
            and self.settings.wake_word_enabled
            and self._wake_armed
            and self.state in ("idle", "error")
            and self.audio_engine._running
            and self.audio_engine._in_stream is not None
        )

    def _wake_armed_effective(self) -> bool:
        """What the dashboard shows as Wake ON/OFF: the dashboard
        toggle AND the Settings master switch. A disarmed toggle reads
        OFF even though wake is enabled; a disabled wake word reads
        OFF even though the toggle is armed."""
        return bool(self._wake_armed and self.settings.wake_word_enabled)

    def _stop_wake_listening(self) -> bool:
        """Close the idle PC-mic wake-listening engine (if it is the
        one running) and clear the detector's buffers, so a later
        re-arm starts from silence instead of a stale phrase tail.
        Never touches a live session's engine — while a session runs
        there is nothing to stop here; the flag alone blocks the
        re-arm after the session stops."""
        if self.state not in ("idle", "error"):
            return False
        if not (self.audio_engine._running and self.audio_engine._in_stream is not None):
            return False
        self.audio_engine.stop()
        self.wake_detector.reset()
        return True

    def set_wake_armed(self, armed: bool) -> Dict[str, Any]:
        """Dashboard wake toggle (mic mode): arm or disarm PC-mic
        wake listening. Disarming closes the mic right now (idle) or
        just sets the flag (live session — the session is untouched
        and the mic stays closed after it stops). Arming re-opens the
        mic when idle, or takes effect at the next stop when a session
        is live. Broadcasts state so every tab's toggle follows.
        Never raises. The flag flip takes `self._lock` so it cannot
        slip between `_on_wake_trigger`'s re-check and its session
        start (both under the same lock): a disarm either lands
        before the trigger is handled — and the trigger is ignored —
        or after the session has started, in which case the mic stays
        closed after it stops, as documented above."""
        with self._lock:
            self._wake_armed = bool(armed)
            armed_now = self._wake_armed
        if armed_now:
            started = self._start_wake_listening()
            if not started and self.state not in ("idle", "error"):
                self._append_log(
                    "System",
                    "Wake listening armed — resumes when the session ends.",
                    kind="system",
                )
        else:
            stopped = self._stop_wake_listening()
            if stopped:
                self._append_log(
                    "System", "Wake listening paused (dashboard toggle).", kind="system"
                )
            elif self.state not in ("idle", "error"):
                self._append_log(
                    "System",
                    "Wake listening paused — takes effect when the session ends.",
                    kind="system",
                )
        self._broadcast_state()
        return {
            "ok": True,
            "wakeArmed": self._wake_armed_effective(),
            "pcWakeActive": self._pc_wake_active(),
        }

    def _start_wake_listening(self) -> bool:
        """Open the PC mic for idle wake-word listening (PC-mic mode
        only). Returns True while listening. A mic that won't open
        degrades to browser-mic wake — the log says so, and the
        dashboard falls back to opening its browser mic because
        `pcWakeActive` stays False. Never raises, never fails boot
        or a session stop."""
        if not self._running:
            return False
        if not self.settings.local_mic_input or not self.settings.wake_word_enabled:
            return False
        if not self._wake_armed:
            # Dashboard toggle paused wake listening — Settings is
            # still on, but the mic stays closed until re-armed.
            return False
        if self.state not in ("idle", "error"):
            return False
        if self.audio_engine._running:
            if self.audio_engine._in_stream is not None:
                return True
            # Engine is running output-only somehow — restart it as
            # input-only rather than leaving the mic closed.
            self.audio_engine.stop()
        try:
            self.audio_engine.start_input(self.settings.input_device)
        except Exception as e:
            self._append_log(
                "System",
                f"PC mic wake listening unavailable ({e}) — browser mic wake only.",
                kind="system",
            )
            return False
        self._append_log(
            "System",
            f"Listening for wake word on PC mic ({self.audio_engine.active_input_label}).",
            kind="system",
        )
        return True

    def _mic_input_wanted(self) -> bool:
        """PC mic as session input: the Settings opt-in, or this
        session's PC-audio override (auto-resume / HUD start)."""
        return bool(self.settings.local_mic_input or self._session_pc_audio)

    def _speaker_wanted(self) -> bool:
        """PC speakers for Rose's voice: Settings opt-in or override."""
        return bool(self.settings.local_speaker_playback or self._session_pc_audio)

    def _dashboard_clients(self) -> List[Any]:
        """Connected clients that can own audio (real dashboard tabs).
        The HUD widget/page connects over the same WS but has no mic,
        so it must never be picked as audio owner."""
        return dashboard_clients(self._ws_clients, self._ws_client_roles)

    def _pick_audio_owner(self, client_id=None):
        """The dashboard tab that owns this session's audio, or None
        for a headless PC-audio start (see src/voice/audio_owner.py)."""
        return pick_audio_owner(self._ws_clients, self._ws_client_roles, client_id)

    def _adopt_audio_owner_if_needed(self, ws) -> None:
        """A dashboard tab just connected while a session is live but
        nobody (usable) owns its audio — e.g. voice auto-resumed
        headless and the PC mic failed, so the fallback "browser mic
        only" had no tab to run in and Gemini heard nothing while
        the UI showed Stop. Hand ownership to this tab; its
        ownsAudio effect then opens the browser mic if the PC mic
        is not feeding the session."""
        with self._lock:
            if self.state in ("idle", "error"):
                return
            owner = self._audio_owner
            if owner is not None and owner in self._ws_clients \
                    and self._ws_client_roles.get(owner, "dashboard") == "dashboard":
                return
            self._audio_owner = ws
        self._append_log(
            "System",
            "Dashboard tab adopted the live voice session's audio.",
            kind="system",
        )
        self._broadcast_state()

    def _note_mic_frame(self, pcm: bytes, sent: bool) -> None:
        """Count mic frames routed to Gemini vs dropped, track peak
        level, and log a one-line diagnostic every ~10s while live —
        so the next "sun nahi raha" report can be pinpointed from
        the log (no frames = mic path dead; frames + near-zero peak
        = wrong/quiet device; drops = gate/mute/owner)."""
        if sent:
            self._mic_frames_sent += 1
            try:
                import array as _array

                samples = _array.array("h")
                samples.frombytes(pcm[: len(pcm) - (len(pcm) % 2)])
                if samples:
                    peak = max(abs(s) for s in samples) / 32768.0
                    if peak > self._mic_peak_level:
                        self._mic_peak_level = peak
            except Exception:
                pass
        else:
            self._mic_frames_dropped += 1
        now = time.monotonic()
        if now - self._mic_diag_last_log >= 10.0 and self.state not in ("idle", "error"):
            self._mic_diag_last_log = now
            client = self.live_client
            logger.info(
                "voice diag: state=%s input=%s muted=%s frames_to_gemini=%d "
                "dropped=%d peak=%.3f gemini_sent=%d gemini_dropped=%d",
                self.state,
                "pc_mic" if self._local_mic_active() else "browser_mic",
                self.muted,
                self._mic_frames_sent,
                self._mic_frames_dropped,
                self._mic_peak_level,
                getattr(client, "audio_frames_sent", -1),
                getattr(client, "audio_frames_dropped", -1),
            )
            self._mic_peak_level = 0.0

    def _local_mic_active(self) -> bool:
        """True only while the PC mic is actually feeding Gemini — PC
        mic wanted (Settings or session override) AND the input
        stream is open AND a session is live. The state guard matters
        since Run 16: while idle the same input stream is open for
        wake-word listening, and that must NOT read as a live input
        (the dashboard would otherwise think the PC mic owns the
        session and suppress browser audio). The dashboard uses this
        to stop sending browser-mic PCM (exactly one live input) and
        to take its mic meter from the backend engine."""
        return bool(
            self._mic_input_wanted()
            and self.state not in ("idle", "error")
            and self.audio_engine._running
            and self.audio_engine._in_stream is not None
        )

    def _local_speaker_active(self) -> bool:
        """True only while Gemini's voice is actually reaching the PC
        speakers — the setting is on AND the output stream is open.
        The dashboard uses this to suppress its own browser playback
        of the same PCM (no double voice); if the engine failed to
        start, the flag stays False and browser playback carries on.

        In PC-mic mode her voice always plays on the speakers, even
        if the speaker setting is off (Run 15): the half-duplex echo
        guard keys off her voice on the engine queue, so the flag
        counts the mic mode as speaker-active too.
        """
        return bool(
            (self._speaker_wanted() or self._local_mic_active())
            and self.audio_engine._running
            and self.audio_engine._out_stream is not None
        )

    def _start_audio_engine(self) -> str:
        """Start the local audio engine for a live session.

        Returns "pc_mic" (PC mic + speakers), "speakers" (browser mic
        + local speakers) or "browser" (no local engine). A failure
        never fails the session — it degrades one step down and the
        log says so; the *_active() flags tell the dashboard which
        path actually won, so browser audio always carries on.
        """
        # A wake-listening engine is already running (input-only) —
        # a plain start() would no-op while _running and the session
        # would end up with no output stream. Stop first, then open
        # in the mode the session asks for.
        self.audio_engine.stop()
        if self._mic_input_wanted():
            try:
                self.audio_engine.start(self.settings.input_device, self.settings.output_device)
                self._append_log(
                    "System",
                    f"PC mic active ({self.audio_engine.active_input_label}) — Rose speaks on PC speakers.",
                    kind="system",
                )
                return "pc_mic"
            except Exception as e:
                self._append_log("System", f"PC mic unavailable ({e}) — browser mic only.", kind="system")
        if self._speaker_wanted():
            try:
                self.audio_engine.start_output(self.settings.output_device)
                self._append_log(
                    "System",
                    f"Local speakers active ({self.audio_engine.active_output_label}).",
                    kind="system",
                )
                return "speakers"
            except Exception as e:
                self._append_log("System", f"Local speakers unavailable ({e}) — browser audio only.", kind="system")
        return "browser"

    def _browser_audio_allowed(self, ws) -> bool:
        """Browser-mic PCM reaches Gemini only while the browser mic
        owns input: the tab must own the audio, the session must not
        be muted, and the PC mic must not be active. Exactly one live
        input — a stale tab's mic must never interleave with the PC
        mic's. The wake-word path below is separate (idle only)."""
        return bool(
            self._audio_owner is ws
            and not self.muted
            and not self._local_mic_active()
        )

    def start_background_workers(self) -> None:
        from src.execution.service import Service
        self.execution = Service(self)
        self.memory_store.interrupt_unfinished_tasks()
        self.cron_scheduler.start()
        self._start_global_hotkey()
        threading.Thread(target=self._amplitude_loop, daemon=True, name="RoseAmpLoop").start()
        threading.Thread(target=self._telemetry_loop, daemon=True, name="RoseTelemetryLoop").start()
        threading.Thread(target=self._vision_loop, daemon=True, name="RoseVisionLoop").start()
        threading.Thread(target=self._start_browser_dashboard_bg, daemon=True, name="RoseBrowserDash").start()
        threading.Thread(target=self.mcp_manager.connect_enabled, daemon=True, name="RoseMcpConnect").start()
        # Update awareness: check GitHub shortly after startup and say so
        # in the log if a newer version exists — the user should never
        # have to guess whether Rose is up to date.
        try:
            from src.core import self_update as _self_update

            def _on_update_available(info: Dict[str, Any]) -> None:
                # Kept for GET /api/update so the dashboard can show
                # the Settings update dot without re-fetching.
                self._update_info = info
                self._append_log(
                    "System",
                    f"Update available: {info.get('behindBy')} new commit(s) on GitHub "
                    f"(running {info.get('currentCommit')}). Bolo 'update karo' — "
                    "main khud update + restart kar lungi.",
                    kind="system",
                )

            _self_update.startup_check_async(_on_update_available)
        except Exception:
            pass
        # Global `rose` command self-heal: shim + user PATH were
        # installer-only, so self-updated installs never got them and
        # `rose` was "not recognized" (12 Dec 2026). Idempotent; log
        # only when something actually changed.
        def _ensure_rose_command() -> None:
            try:
                from src.core.command_shim import ensure_global_command

                result = ensure_global_command()
                if result.get("changed"):
                    self._append_log(
                        "System", result["message"], kind="system"
                    )
                elif not result.get("ok"):
                    self._append_log(
                        "System", result["message"], kind="system"
                    )
            except Exception:
                pass

        threading.Thread(
            target=_ensure_rose_command, daemon=True, name="RoseCommandShim"
        ).start()
        threading.Thread(target=self.rag_index.index_roots, daemon=True, name="RoseRagIndex").start()
        self.telegram_bridge.sync_with_settings()
        # Agent Link: detection shells out to the Tailscale CLI, so it
        # runs off the startup path; off by default = instant no-op.
        threading.Thread(target=self.agent_link.sync, daemon=True, name="RoseAgentLinkSync").start()
        if getattr(self.settings, "floating_hud_on_start", False):
            threading.Thread(target=self.desktop_hud.show, daemon=True, name="RoseHudBoot").start()
        # Idle wake listening on the PC mic (mic mode only) — no
        # browser tab needed to wake Rose. A mic that won't open just
        # logs it; browser-mic wake still works.
        self._start_wake_listening()
        # Voice was on when the last process died (e.g. update restart)?
        # Bring it back without waiting for a button press.
        self._maybe_auto_resume_voice()

    def _emit_vision_frame(self, b64: str) -> None:
        if not b64:
            return
        self.live_client.send_video_frame_threadsafe(b64)
        try:
            active_win = self.controller.get_active_window_title() or "Desktop"
        except Exception:
            active_win = "Desktop"
        self._broadcast(
            {
                "type": "vision_frame",
                "imageBase64": b64,
                "activeWindow": active_win,
                "ts": _now_label(),
            }
        )

    def _vision_loop(self) -> None:
        last_hash = ""
        last_sent_ts = 0.0
        while self._running:
            try:
                if self.live_client.is_connected and self.settings.send_screenshots and self.state not in ("idle", "error"):
                    b64 = self.controller.capture_screenshot_base64(max_width=1600, quality=75)
                    if b64:
                        digest = hashlib.sha1(b64.encode("ascii")).hexdigest()
                        now = time.monotonic()
                        if digest != last_hash or (now - last_sent_ts) >= 8.0:
                            self._emit_vision_frame(b64)
                            last_hash = digest
                            last_sent_ts = now
                else:
                    last_hash = ""
                    last_sent_ts = 0.0
            except Exception:
                pass
            time.sleep(1.5)

    def _start_browser_dashboard_bg(self) -> None:
        if not self.browser_provider.is_available():
            return
        res = self.browser_provider.start_dashboard(port=4848)
        if res.get("ok"):
            self._append_log(
                "System",
                f"agent-browser dashboard active at {self.browser_provider.DASHBOARD_URL} (Real Chrome: {self.settings.chrome_profile}, headed={self.settings.browser_headed})",
                kind="system",
            )

    def stop_all(self) -> None:
        self._running = False
        if getattr(self, "execution", None):
            self.execution.close()
        if getattr(self, "telegram_bridge", None):
            self.telegram_bridge.stop()
        if getattr(self, "agent_link", None):
            self.agent_link.stop()
        if getattr(self, "desktop_hud", None):
            self.desktop_hud.shutdown()
        if getattr(self, "extension_bridge", None) is not None:
            self.extension_bridge.detach()
        self.cron_scheduler.stop()
        self.stop_session()
        if getattr(self, "intelligence", None) is not None:
            self.intelligence.stop()
        if getattr(self, "controller", None) is not None:
            try:
                self.controller.close()
            except Exception:
                pass

    def _start_global_hotkey(self) -> None:
        try:
            self._hotkey_listener = keyboard.GlobalHotKeys({"<ctrl>+<alt>+g": self._hotkey_wake})
            self._hotkey_listener.daemon = True
            self._hotkey_listener.start()
        except Exception:
            pass

    def _hotkey_wake(self) -> None:
        if self.state in ("idle", "error"):
            self.start_session()
        else:
            self.stop_session()

    def _amplitude_loop(self) -> None:
        last_sent_zero = True
        while self._running:
            # While idle the engine only runs for PC-mic wake listening —
            # the mic meter still flows then, so the dashboard shows the
            # PC mic is alive for "Hey Rose".
            active = self.audio_engine._running and (
                self.state not in ("idle", "error") or self._pc_wake_active()
            )
            if active or not last_sent_zero:
                mic = round(self.mic_amp if active else 0.0, 4)
                spk = round(self.speaker_amp if active else 0.0, 4)
                self._broadcast({"type": "amplitude", "mic": mic, "speaker": spk})
                if getattr(self, "desktop_hud", None):
                    self.desktop_hud.update_live_state(
                        state=self.state,
                        muted=self.muted,
                        mic_amp=float(mic),
                        speaker_amp=float(spk),
                    )
                last_sent_zero = not active
            time.sleep(0.05)

    def get_telemetry(self) -> Dict[str, Any]:
        vm = psutil.virtual_memory()
        bat = psutil.sensors_battery()
        try:
            w, h = pyautogui.size()
        except Exception:
            w, h = 0, 0
        try:
            active_win = self.controller.get_active_window_title()
        except Exception:
            active_win = ""
        return {
            "cpuPercent": round(psutil.cpu_percent(interval=None), 1),
            "ramPercent": round(vm.percent, 1),
            "ramUsedGB": round((vm.total - vm.available) / (1024**3), 2),
            "ramTotalGB": round(vm.total / (1024**3), 2),
            "batteryPercent": round(bat.percent, 0) if bat else None,
            "powerPlugged": bool(bat.power_plugged) if bat else None,
            "screenWidth": w,
            "screenHeight": h,
            "activeWindow": active_win or "Desktop",
        }

    def _telemetry_loop(self) -> None:
        psutil.cpu_percent(interval=None)
        while self._running:
            try:
                if self._ws_clients:
                    self._broadcast({"type": "telemetry", "telemetry": self.get_telemetry()})
            except Exception:
                pass
            time.sleep(2.0)

    def _broadcast(self, payload: Dict[str, Any]) -> None:
        loop = self._ws_loop
        if loop is None or loop.is_closed() or not self._ws_clients:
            return
        msg = json.dumps(payload)
        clients = list(self._ws_clients)

        async def _send_all():
            stale = []
            for ws in clients:
                try:
                    await ws.send(msg)
                except Exception:
                    stale.append(ws)
            for ws in stale:
                self._ws_clients.discard(ws)
                self._ws_client_roles.pop(ws, None)

        try:
            asyncio.run_coroutine_threadsafe(_send_all(), loop)
        except Exception:
            pass

    def _broadcast_bytes(self, data: bytes) -> None:
        loop = self._ws_loop
        ws = self._audio_owner
        if loop is None or loop.is_closed() or ws is None or not data:
            return

        async def _send_bin():
            if ws is self._audio_owner:
                try:
                    await ws.send(data)
                except Exception:
                    return

        try:
            asyncio.run_coroutine_threadsafe(_send_bin(), loop)
        except Exception:
            pass

    def _broadcast_state(self) -> None:
        self._broadcast(
            {
                "type": "state",
                "state": self.state,
                "status": self.status_text,
                "muted": self.muted,
                "modelId": self.settings.model_id,
                "audioOwner": str(self._audio_owner.id) if self._audio_owner else None,
                "localSpeakerActive": self._local_speaker_active(),
                "localMicActive": self._local_mic_active(),
                "pcWakeActive": self._pc_wake_active(),
                "wakeArmed": self._wake_armed_effective(),
                "inceptionModelId": self.settings.inception_model_id,
                "liveConnected": self.live_client.is_connected,
                "activeInput": self.audio_engine.active_input_label,
                "activeOutput": self.audio_engine.active_output_label,
            }
        )
        if getattr(self, "desktop_hud", None):
            try:
                runs = (self.multi_agent.get_overview() or {}).get("runs") or []
                active_w = sum(1 for r in runs if r.get("status") in ("RUNNING", "QUEUED"))
            except Exception:
                active_w = 0
            self.desktop_hud.update_live_state(state=self.state, muted=self.muted, active_workers=active_w)

    def _set_state(self, state: str, status: str) -> None:
        with self._lock:
            self.state = state
            self.status_text = status
        self._broadcast_state()

    def _reset_stream_logs(self) -> None:
        flushed: List[Dict[str, Any]] = []
        with self._lock:
            for attr in ("_active_in_log_id", "_active_out_log_id"):
                aid = getattr(self, attr, None)
                if aid is not None:
                    for e in reversed(self._logs):
                        if e["id"] == aid and not e.get("_file_flushed"):
                            e["_file_flushed"] = True
                            flushed.append(dict(e))
                            break
            self._active_in_log_id = None
            self._active_out_log_id = None
        root = self.workspace_info.get("root") if isinstance(getattr(self, "workspace_info", None), dict) else None
        for item in flushed:
            append_agent_log_file(item["who"], item["text"], item.get("kind", "chat"), item.get("ts"), root=root)
        # Streamed text just finalized — save it now, not on the throttle.
        self._persist_chat_log(force=True)

    def _upsert_stream_log(
        self,
        who: str,
        chunk: str,
        active_attr: str,
        finished: bool,
        other_attr: Optional[str] = None,
    ) -> None:
        if not chunk:
            return
        clean_chunk = chunk.replace("\r", " ").replace("\n", " ")
        event_type = "log"
        target_entry: Optional[Dict[str, Any]] = None
        with self._lock:
            if other_attr:
                setattr(self, other_attr, None)
            active_id = getattr(self, active_attr)
            if active_id is not None:
                for entry in reversed(self._logs):
                    if entry["id"] == active_id:
                        existing = entry["text"]
                        if (
                            existing
                            and not existing[-1].isspace()
                            and clean_chunk
                            and not clean_chunk[0].isspace()
                            and clean_chunk[0] not in ".,!?;:'\")]}%"
                        ):
                            entry["text"] = f"{existing} {clean_chunk}"
                        else:
                            entry["text"] = f"{existing}{clean_chunk}"
                        target_entry = dict(entry)
                        event_type = "log_update"
                        break
            if target_entry is None:
                self._log_seq += 1
                entry = {
                    "id": self._log_seq,
                    "ts": _now_label(),
                    "atMs": int(time.time() * 1000),
                    "who": who,
                    "text": clean_chunk.lstrip(),
                    "kind": "chat",
                }
                self._logs.append(entry)
                setattr(self, active_attr, entry["id"])
                target_entry = dict(entry)
        if finished and target_entry is not None:
            with self._lock:
                for e in reversed(self._logs):
                    if e["id"] == target_entry["id"]:
                        if not e.get("_file_flushed"):
                            e["_file_flushed"] = True
                            root = self.workspace_info.get("root") if isinstance(getattr(self, "workspace_info", None), dict) else None
                            append_agent_log_file(e["who"], e["text"], e.get("kind", "chat"), e.get("ts"), root=root)
                        break
            # A finished voice/text turn must survive an update restart
            # even if no _append_log/_reset_stream_logs follows it.
            self._persist_chat_log(force=True)
        self._broadcast({"type": event_type, "entry": target_entry})

    def _on_multi_agent_update(self, rec: Dict[str, Any]) -> None:
        self._broadcast({"type": "multi_agent_update", "run": rec})
        status = str(rec.get("status") or "")
        rid = str(rec.get("runId") or "")
        if not rid or status not in ("COMPLETED", "PARTIAL", "FAILED", "CANCELLED"):
            return
        with self._lock:
            if rid in self._notified_ma_runs:
                return
            self._notified_ma_runs.add(rid)
        summary = str((rec.get("result") or {}).get("voiceSummary") or f"Status: {status}").strip()
        self._append_log("Multi-Agent", f"[{status}] {summary}", kind="system")
        if self.live_client.is_connected:
            try:
                self.live_client.send_text_prompt_threadsafe(
                    f"[Multi-Agent Run Finished ({status}, runId={rid})]: {summary}. "
                    "Tell the user honestly what succeeded or failed based strictly on these verified facts."
                )
            except Exception:
                pass

    def _ensure_commands(self) -> None:
        if not hasattr(self, "_commands"):
            self._commands = deque(maxlen=120)
        if not hasattr(self, "_command_seq"):
            self._command_seq = 0
        if not hasattr(self, "_stream_tls"):
            self._stream_tls = threading.local()

    def _on_command_stream(self, stdout: str, stderr: str) -> None:
        self._ensure_commands()
        cmd_id = getattr(self._stream_tls, "cmd_id", None)
        if cmd_id is None:
            return
        self._update_command_output(cmd_id, stdout, stderr)

    def _update_command_output(self, cmd_id: int, stdout: str, stderr: str) -> None:
        self._ensure_commands()
        lock = getattr(self, "_lock", None) or nullcontext()
        updated: Optional[Dict[str, Any]] = None
        with lock:
            for item in reversed(self._commands):
                if item["id"] == cmd_id and item["status"] == "running":
                    item["stdout"] = (stdout or "")[:4000]
                    item["stderr"] = (stderr or "")[:2000]
                    updated = dict(item)
                    break
        if updated is not None and getattr(self, "_ws_loop", None) is not None:
            self._broadcast({"type": "command", "command": updated})

    def _on_background_ps_event(self, cmd_id: Optional[int], event_type: str, payload: Dict[str, Any]) -> None:
        if cmd_id is None:
            return
        if event_type == "stream":
            self._update_command_output(cmd_id, str(payload.get("stdout") or ""), str(payload.get("stderr") or ""))
            return
        if event_type == "finish":
            res = payload.get("result") if isinstance(payload.get("result"), dict) else {}
            duration_ms = int(payload.get("durationMs") or 0)
            stdout, _, exit_code, summary = self._record_command_finish(cmd_id, res, duration_ms)
            ok = bool(res.get("ok"))
            icon = "✓" if ok else "✗"
            job_id = str(payload.get("jobId") or "")
            preview = str(payload.get("preview") or "")
            self._append_log(
                "Action",
                f"{icon} run_powershell ({job_id}) finished (exit {exit_code if exit_code is not None else 0}): {summary}",
                kind="action",
            )
            if (
                getattr(self, "live_client", None) is not None
                and getattr(self.live_client, "is_connected", False)
                and getattr(self, "_audio_owner", None) is not None
            ):
                tail = (stdout or "").strip().splitlines()[-3:]
                tail_str = " | ".join(tail)[:280]
                self.live_client.send_text_threadsafe(
                    f"[BACKGROUND TERMINAL UPDATE] PowerShell job {job_id} ('{preview}') finished with ok={ok}, exitCode={exit_code}. "
                    f"Output tail: {tail_str}. Verify the final state cleanly and update the user honestly."
                )

    def _record_command_start(self, source: str, name: str, command: str) -> Dict[str, Any]:
        self._ensure_commands()
        lock = getattr(self, "_lock", None) or nullcontext()
        with lock:
            self._command_seq += 1
            entry: Dict[str, Any] = {
                "id": self._command_seq,
                "ts": _now_label(),
                "atMs": int(time.time() * 1000),
                "source": source,
                "tool": name,
                "command": command,
                "status": "running",
                "exitCode": None,
                "durationMs": None,
                "stdout": "",
                "stderr": "",
                "summary": "",
            }
            self._commands.append(entry)
            snapshot = dict(entry)
        if getattr(self, "_ws_loop", None) is not None:
            self._broadcast({"type": "command", "command": snapshot})
        return snapshot

    def _record_command_finish(
        self,
        entry_id: int,
        res: Optional[Dict[str, Any]],
        duration_ms: int,
    ) -> Tuple[str, str, Optional[int], str]:
        self._ensure_commands()
        stdout, stderr, exit_code, summary = _extract_command_output(
            next((c["tool"] for c in reversed(self._commands) if c["id"] == entry_id), ""),
            res,
        )
        if isinstance(res, dict) and res.get("runningInBackground"):
            status = "running"
            summary = f"Running in terminal '{res.get('session') or 'default'}' ({res.get('jobId') or 'bg'})..."
        elif isinstance(res, dict) and (res.get("declined") or res.get("blocked")):
            status = "blocked"
        elif isinstance(res, dict) and res.get("ok") and res.get("doNotClaimDone"):
            status = "unverified"
        elif isinstance(res, dict) and res.get("ok"):
            status = "ok"
        else:
            status = "failed"
        lock = getattr(self, "_lock", None) or nullcontext()
        updated: Optional[Dict[str, Any]] = None
        with lock:
            for item in reversed(self._commands):
                if item["id"] == entry_id:
                    item["status"] = status
                    item["exitCode"] = exit_code
                    item["durationMs"] = duration_ms
                    item["stdout"] = stdout
                    item["stderr"] = stderr
                    item["summary"] = summary
                    updated = dict(item)
                    break
        if updated is not None and getattr(self, "_ws_loop", None) is not None:
            self._broadcast({"type": "command", "command": updated})
        return stdout, stderr, exit_code, summary

    def _run_tracked_tool(
        self,
        source: str,
        name: str,
        args: Optional[Dict[str, Any]],
        click_attempts: Optional[ClickAttempts] = None,
    ) -> Tuple[Dict[str, Any], str, int, str, str, Optional[int]]:
        cmd_preview = _format_command_preview(name, args)
        short_preview = (cmd_preview[:140] + "...") if len(cmd_preview) > 140 else cmd_preview
        src_tag = f" ({source})" if source and source != "Voice" else ""
        if short_preview:
            self._append_log("Action", f"▶ {name}: {short_preview}{src_tag}", kind="action")
        else:
            self._append_log("Action", f"▶ {name}{src_tag}", kind="action")
        cmd_entry = self._record_command_start(source, name, cmd_preview)
        self._stream_tls.cmd_id = cmd_entry["id"]
        started = time.monotonic()
        try:
            if source == "Voice":
                click_attempts = getattr(self, "_voice_click_attempts", None)
            res = (click_attempts.execute(self.controller, name, args or {}) if click_attempts else
                   self.controller.execute(name, args or {}))
        finally:
            self._stream_tls.cmd_id = None
        res = _annotate_tool_result(name, args, res)
        duration_ms = max(0, int((time.monotonic() - started) * 1000))
        stdout, stderr, exit_code, _ = self._record_command_finish(cmd_entry["id"], res, duration_ms)
        return res, cmd_preview, duration_ms, stdout, stderr, exit_code

    def clear_commands(self) -> None:
        self._ensure_commands()
        with self._lock:
            self._commands.clear()
        self._broadcast({"type": "commands_cleared"})

    # -- Dashboard chat persistence -------------------------------------
    def _chat_log_path(self) -> str:
        return os.path.join(get_workspace_paths()["config_dir"], "dashboard_chat.json")

    def _restore_chat_log(self) -> None:
        try:
            with open(self._chat_log_path(), encoding="utf-8") as fh:
                entries = json.load(fh)
            if not isinstance(entries, list):
                return
            restored = 0
            for entry in entries:
                if isinstance(entry, dict) and entry.get("text") is not None:
                    self._logs.append(entry)
                    restored += 1
                    if isinstance(entry.get("id"), int):
                        self._log_seq = max(self._log_seq, entry["id"])
            if restored:
                # Visible in rose_runtime.log so a missing history can be
                # diagnosed instead of guessed at (11 Dec 2026).
                print(f"[chat] restored {restored} dashboard chat entries")
        except Exception:
            pass  # missing/corrupt file = fresh chat, never break boot

    def _persist_chat_log(self, force: bool = False) -> None:
        now = time.time()
        if not force and now - self._chat_log_saved_at < 1.0:
            return
        self._chat_log_saved_at = now
        try:
            with self._lock:
                entries = [
                    {k: v for k, v in e.items() if not k.startswith("_")}
                    for e in self._logs
                ]
            path = self._chat_log_path()
            os.makedirs(os.path.dirname(path), exist_ok=True)
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(entries, fh, ensure_ascii=False)
            os.replace(tmp, path)
        except Exception:
            pass  # best-effort; chat must never break on a save fault

    def _append_log(self, who: str, text: str, kind: str = "chat") -> None:
        with self._lock:
            self._log_seq += 1
            entry = {
                "id": self._log_seq,
                "ts": _now_label(),
                "atMs": int(time.time() * 1000),
                "who": who,
                "text": text,
                "kind": kind,
                # Which conversation this line belongs to, so the
                # dashboard sidebar can show/delete chats separately
                # (entries saved before this have no stamp = "main").
                "sessionId": getattr(
                    self, "_active_text_session_id", DEFAULT_SESSION_ID
                ),
            }
            self._logs.append(entry)
        root = self.workspace_info.get("root") if isinstance(getattr(self, "workspace_info", None), dict) else None
        append_agent_log_file(who, text, kind, entry["ts"], root=root)
        self._broadcast({"type": "log", "entry": entry})
        self._persist_chat_log()

    def get_snapshot(self) -> Dict[str, Any]:
        self._refresh_env_settings()
        env_ov = get_env_overrides()
        with self._lock:
            return {
                "state": self.state,
                "status": self.status_text,
                "muted": self.muted,
                "liveConnected": self.live_client.is_connected,
                "wsPort": self.ws_port,
                "audioOwner": str(self._audio_owner.id) if self._audio_owner else None,
                "localSpeakerActive": self._local_speaker_active(),
                "localMicActive": self._local_mic_active(),
                "pcWakeActive": self._pc_wake_active(),
                "wakeArmed": self._wake_armed_effective(),
                "settings": public_settings(self.settings),
                "envSources": {
                    "api_key": "api_key" in env_ov,
                    "inception_api_key": "inception_api_key" in env_ov,
                    "tavily_api_key": "tavily_api_key" in env_ov,
                    "openrouter_api_key": "openrouter_api_key" in env_ov,
                    "openai_api_key": "openai_api_key" in env_ov,
                    "opencode_api_key": "opencode_api_key" in env_ov,
                    "custom_provider_api_key": "custom_provider_api_key" in env_ov,
                    "nvidia_api_key": "nvidia_api_key" in env_ov,
                    "cloudflare_api_key": "cloudflare_api_key" in env_ov,
                    "zai_api_key": "zai_api_key" in env_ov,
                },
                "providerStatus": self.get_provider_models_status(force=False),
                "availableVoices": AVAILABLE_VOICES,
                "languageModes": LANGUAGE_MODES,
                "discoveredModels": list(self.discovered_models),
                "discoveredInceptionModels": list(self.discovered_inception_models),
                "audioDevices": list_audio_devices(),
                "chromeProfiles": self.browser_provider.list_profiles(),
                "activeChromeProfile": self.browser_provider._effective_profile(),
                "mainChromeProfile": self.browser_provider.get_main_profile_id(),
                "browserDashboardUrl": self.browser_provider.DASHBOARD_URL,
                "agentBrowserAvailable": self.browser_provider.is_available(),
                "wakeAvailable": self.wake_detector.is_available(),
                "cdpChromeConnected": self.browser_provider._has_cdp_chrome(9222)
                or self.browser_provider._has_real_chrome_devtools(),
                "realChromeSyncEnabled": self.browser_provider._has_real_chrome_devtools(),
                "workspaceRoot": self.workspace_info.get("root", ""),
                "workspacePaths": self.workspace_info.get("paths", {}),
                "pcAgents": agent_caller.discover_pc_agents(
                    include_windows=False,
                    include_sessions=False,
                ).get("allDetected", []),
                "intelligenceOverview": self.intelligence.get_overview(),
                "multiAgent": self.multi_agent.get_overview(),
                "mcpServers": self.mcp_manager.list_servers(),
                "macros": self.macro_recorder.list_macros(),
                "ragStatus": self.rag_index.status(),
                "telegramStatus": self.telegram_bridge.status(),
                "agentLink": self.agent_link.status(),
                "desktopHud": self.desktop_hud.status(),
                "extensionBridge": self.extension_bridge.status(),
                "vaultEntries": self.vault.list_entries_blind(),
                "memoryFiles": self.consolidator.read_files(),
                "activeInput": self.audio_engine.active_input_label,
                "activeOutput": self.audio_engine.active_output_label,
                "logs": list(self._logs),
                "commands": list(getattr(self, "_commands", ())),
                "compaction": self._compactor.get_stats(),
                "textSession": {
                    "sessionId": getattr(self, "_active_text_session_id", DEFAULT_SESSION_ID),
                    "restored": getattr(self, "_session_restored", False),
                    "messages": len(self._text_history),
                    "savedAt": getattr(self, "_session_saved_at", None),
                    "resetMode": str(getattr(self.settings, "session_reset_mode", "manual") or "manual"),
                    "resetAtHour": getattr(self.settings, "session_reset_at_hour", 4),
                    "resetIdleMinutes": getattr(self.settings, "session_reset_idle_minutes", 0),
                },
                "tasks": self.memory_store.list_tasks(),
                "telemetry": self.get_telemetry(),
                "memories": self.memory_store.list_recent_memories(40),
                "cronJobs": self.memory_store.list_cron_jobs(include_disabled=True),
            }

    def _build_agent_context(self, query: str = "", include_rag: bool = False) -> str:
        """Build token-budgeted SOUL/IDENTITY/MEMORY + top recalled memories (+ optional RAG)."""
        base = ""
        try:
            base = self.consolidator.build_compact_prompt_context(query=query)
        except Exception:
            base = self.memory_store.build_context_snapshot(query)
        if include_rag and query.strip():
            try:
                rag_hits = self.rag_index.search(query, top_k=3).get("hits") or []
                if rag_hits:
                    rag_lines = [
                        f"- {h['relPath']}:{h['startLine']}-{h['endLine']} ({h['symbolHint'] or 'match'})"
                        for h in rag_hits
                    ]
                    base = (base + "\n\nLocal Indexed Code/Docs Matches:\n" + "\n".join(rag_lines)).strip()
            except Exception:
                pass
        return base

    def _record_turn(self, speaker: str, text: str, source: str = "chat") -> None:
        consolidator = getattr(self, "consolidator", None)
        if consolidator is not None and text.strip():
            consolidator.record_turn(speaker, text, source=source)

    def _record_exchange(self, user_text: str, reply: str, source: str, batch_reason: str) -> None:
        consolidator = getattr(self, "consolidator", None)
        if consolidator is None:
            return
        consolidator.record_turn("User", user_text, source=source)
        consolidator.record_turn("Rose", reply, source=source)
        if consolidator.pending_turn_count() >= 6:
            self._trigger_consolidation_bg(reason=batch_reason)

    def _trigger_consolidation_bg(self, reason: str = "session_end", force: bool = False) -> None:
        """Run MemoryConsolidatorAgent asynchronously without blocking audio or UI threads."""
        consolidator = getattr(self, "consolidator", None)
        if consolidator is None:
            return
        if not force and consolidator.pending_turn_count() == 0:
            return

        def _job():
            try:
                res = consolidator.consolidate(reason=reason, force=force)
                if res.get("ok") and not res.get("skipped"):
                    self._broadcast({"type": "memory_files_changed", "memoryFiles": consolidator.read_files()})
            except Exception:
                pass

        threading.Thread(target=_job, daemon=True, name="RoseMemoryConsolidator").start()

    def _dispatch_hook(
        self, event: str, payload: Optional[Dict[str, Any]] = None, *, background: bool = False
    ) -> None:
        """Fire a lifecycle event at the hook registry (Run 71, OpenClaw
        internal hooks).

        Hooks run synchronously in this thread and the registry already
        isolates a failing handler — this extra try/except is belt and
        braces so a hook can never break a session, a reply, or boot.

        ``background=True`` (Run 74) sends the event through the
        registry's bounded fire-and-forget dispatch instead: the caller
        never waits on a hook, so a slow hook cannot delay the reply
        thread. Only after-the-fact events use it (``message:replied``)
        — ordering-sensitive events (session start/end, wake, compact
        boundaries) stay synchronous.
        """
        try:
            if background:
                self.hooks.dispatch_async(event, payload or {})
            else:
                self.hooks.dispatch(event, payload or {})
        except Exception:
            logger.exception("Hook dispatch failed for event %s", event)

    def list_hooks(self) -> Dict[str, Any]:
        """The installed hook catalog (Run 71): summaries, load errors,
        and stats — the dashboard's view of what reacts to lifecycle
        events. Served to the dashboard at GET /api/hooks (Run 75)."""
        return {
            "ok": True,
            "hooks": self.hooks.list(),
            "errors": dict(self.hooks.errors),
            "stats": self.hooks.get_stats(),
        }

    # -- text-history context compaction (Run 72, OpenClaw) -----------
    def _summarize_history(self, previous_summary: str, messages: List[Dict[str, str]]) -> str:
        """Summarizer for the compactor: one short call on the session's
        own chosen text-provider model (OpenClaw's rule — compaction runs on
        the session's own model and account), no tools, low reasoning
        effort so it stays cheap. Raises on any failure; the compactor
        catches that and falls back to the degraded extractive summary."""
        transcript = []
        if previous_summary.strip():
            transcript.append(f"[Previous summary — update it in place, keep what is still true]\n{previous_summary.strip()}")
        for message in messages:
            role = "User" if message.get("role") == "user" else "Rose"
            transcript.append(f"{role}: {message.get('content') or ''}")
        prompt = (
            "Summarize this earlier conversation into a compact checkpoint (max ~1500 characters) "
            "that lets a future turn continue without the full transcript. Keep, in fixed order: "
            "(1) decisions made, (2) pending/open tasks, (3) facts about the user, their PC and "
            "projects, (4) the user's key requests, quoted briefly in their own words. "
            "Drop greetings and chit-chat. Write plainly, no preamble.\n\n"
            + "\n\n".join(transcript)
        )
        # The session's own chosen text provider (Mercury by default),
        # no fallback: a summarizer failure degrades to the extractive
        # summary exactly as before, it must not silently switch brain.
        provider_id = self._chosen_text_provider_id() or "mercury"
        reply, _used = self._run_text_brain(
            provider_id,
            allow_fallback=False,
            user_prompt=prompt,
            on_tool_call=lambda name, args: (_ for _ in ()).throw(
                RuntimeError("Compaction must not run tools")
            ),
            memory_context="",
            prior_history=[],
            max_steps=2,
            reasoning_effort="low",
            declarations=[],
        )
        return reply

    # -- text-history session persistence (Run 73, OpenClaw) ---------
    def _restore_text_session(self, session_id: Optional[str] = None) -> None:
        """Restore the text session (history + compaction checkpoint)
        saved by an earlier process. Never raises — a missing or bad
        file just means an empty history, exactly like a fresh boot."""
        try:
            store = getattr(self, "_session_store", None)
            if store is None:
                return
            active = session_id or getattr(
                self, "_active_text_session_id", DEFAULT_SESSION_ID
            )
            state = store.load(active)
            if not state:
                return
            compactor = getattr(self, "_compactor", None)
            if compactor is not None:
                compactor.restore_state(state.get("compactor") or {})
            self._text_history = list(state.get("history") or [])
            self._active_text_session_id = active
            self._session_restored = True
            logger.info(
                "Restored text session %s: %d messages, %d prior compactions",
                active,
                len(self._text_history),
                compactor.compactions if compactor is not None else 0,
            )
        except Exception:
            logger.exception("Text session restore failed; starting with empty history")

    def _persist_text_session(self) -> None:
        """Best-effort save of the *active* text session (history +
        checkpoint). Never raises — a failed save is logged and the
        turn goes on."""
        try:
            store = getattr(self, "_session_store", None)
            compactor = getattr(self, "_compactor", None)
            if store is None or compactor is None:
                return
            if store.save(
                history=list(self._text_history),
                compactor=compactor.export_state(),
                session_id=getattr(
                    self, "_active_text_session_id", DEFAULT_SESSION_ID
                ),
            ):
                self._session_saved_at = time.time()
        except Exception:
            logger.exception("Text session persist failed")

    # -- multi-session text sessions (Run 76, OpenClaw sessionId) ---
    def list_text_sessions(self) -> Dict[str, Any]:
        """Inventory for the dashboard (GET /api/sessions) and Telegram
        /sessions: every stored session + which one is active. Never
        raises — a store fault returns an empty list, not an error."""
        try:
            store = getattr(self, "_session_store", None)
            sessions = store.list_sessions() if store is not None else []
        except Exception:
            logger.exception("Text session list failed")
            sessions = []
        active = getattr(self, "_active_text_session_id", DEFAULT_SESSION_ID)
        for entry in sessions:
            entry["active"] = entry.get("sessionId") == active
        return {
            "ok": True,
            "activeSessionId": active,
            "sessions": sessions,
        }

    def new_text_session(
        self, label: Optional[str] = None, reason: Optional[str] = None
    ) -> Dict[str, Any]:
        """OpenClaw's ``/new`` reset boundary, Rose-shaped: the
        current session is saved as-is, then a fresh session id
        becomes active with empty history and a fresh checkpoint.
        Nothing is deleted — the old session stays resumable via
        ``switch_text_session``. ``reason`` (``"daily"`` / ``"idle"``)
        marks an automatic rollover (Run 77) and rides along in the
        ``session:new`` hook payload and the return dict. Never raises.
        """
        try:
            store = getattr(self, "_session_store", None)
            if store is None:
                return {"ok": False, "error": "Session store unavailable"}
            previous = getattr(self, "_active_text_session_id", DEFAULT_SESSION_ID)
            label = (label or "").strip() or None
            self._persist_text_session()
            session_id = store.create_session()
            self._active_text_session_id = session_id
            self._text_history = []
            self._compactor = TranscriptCompactor()
            self._session_restored = False
            self._persist_text_session()
            if label:
                store.rename_session(session_id, label)
            logger.info("New text session %s (was %s)", session_id, previous)
            hook_payload: Dict[str, Any] = {
                "sessionId": session_id,
                "previousSessionId": previous,
            }
            if reason:
                hook_payload["resetReason"] = reason
            self._dispatch_hook("session:new", hook_payload)
            result: Dict[str, Any] = {
                "ok": True,
                "sessionId": session_id,
                "previousSessionId": previous,
                "label": label,
            }
            if reason:
                result["resetReason"] = reason
            return result
        except Exception as exc:
            logger.exception("New text session failed")
            return {"ok": False, "error": str(exc)}

    def _maybe_rollover_text_session(self) -> Optional[Dict[str, Any]]:
        """OpenClaw ``session.reset`` (Run 77): roll the active text
        session over when the configured policy says it is stale
        (daily local-hour boundary, or idle window — whichever went
        stale first). Checked only on a user message, before the turn
        is processed, so the fresh session gets the message and no
        system event can ever trigger or extend a rollover. ``"manual"``
        (the default) never rolls over. The old session is saved, not
        deleted, and a ``session:new`` hook fires with
        ``resetReason`` — exactly like an explicit ``/new``. Never
        raises; returns the ``new_text_session`` result, or None when
        no rollover was due."""
        try:
            store = getattr(self, "_session_store", None)
            if store is None:
                return None
            mode = str(
                getattr(self.settings, "session_reset_mode", "manual")
                or "manual"
            ).strip().lower()
            if mode not in ("daily", "idle"):
                return None
            active = getattr(self, "_active_text_session_id", DEFAULT_SESSION_ID)
            state = store.load(active)
            if state is None:
                return None
            reason = evaluate_session_reset(
                state.get("createdAt"),
                state.get("updatedAt"),
                mode,
                at_hour=getattr(self.settings, "session_reset_at_hour", 4),
                idle_minutes=getattr(
                    self.settings, "session_reset_idle_minutes", 0
                ),
            )
            if reason is None:
                return None
            res = self.new_text_session(reason=reason)
            if res.get("ok"):
                logger.info(
                    "Text session auto-reset (%s): %s -> %s",
                    reason,
                    res.get("previousSessionId"),
                    res.get("sessionId"),
                )
                self._append_log(
                    "System",
                    f"Session auto-reset ({reason}): started a new text "
                    "session. Previous session saved; switch back from "
                    "/sessions.",
                    kind="system",
                )
            return res
        except Exception:
            logger.exception("Session auto-reset check failed")
            return None

    def switch_text_session(self, session_id: str) -> Dict[str, Any]:
        """Resume a stored session: save the active one, then restore
        the target's history + checkpoint. Unknown ids fail honestly
        and leave the active session untouched. Never raises."""
        try:
            store = getattr(self, "_session_store", None)
            if store is None:
                return {"ok": False, "error": "Session store unavailable"}
            active = getattr(self, "_active_text_session_id", DEFAULT_SESSION_ID)
            if session_id == active:
                return {"ok": True, "sessionId": active, "alreadyActive": True}
            if not store.session_exists(session_id):
                return {"ok": False, "error": f"Unknown session {session_id!r}"}
            state = store.load(session_id)
            if state is None:
                return {"ok": False, "error": f"Unknown session {session_id!r}"}
            self._persist_text_session()
            self._compactor = TranscriptCompactor()
            self._compactor.restore_state(state.get("compactor") or {})
            self._text_history = list(state.get("history") or [])
            self._active_text_session_id = session_id
            self._session_restored = True
            self._session_saved_at = state.get("updatedAt")
            logger.info(
                "Switched text session to %s: %d messages",
                session_id,
                len(self._text_history),
            )
            return {"ok": True, "sessionId": session_id, "messages": len(self._text_history)}
        except Exception as exc:
            logger.exception("Text session switch failed")
            return {"ok": False, "error": str(exc)}

    def rename_text_session(
        self, session_id: str, label: Optional[str]
    ) -> Dict[str, Any]:
        """Set (or clear) a session's display label. Renaming the
        active session needs no switch — the label lives in the file.
        Never raises."""
        try:
            store = getattr(self, "_session_store", None)
            if store is None:
                return {"ok": False, "error": "Session store unavailable"}
            if store.rename_session(session_id, label):
                return {"ok": True, "sessionId": session_id, "label": label}
            return {"ok": False, "error": f"Unknown session {session_id!r}"}
        except Exception as exc:
            logger.exception("Text session rename failed")
            return {"ok": False, "error": str(exc)}

    def delete_text_session(self, session_id: str) -> Dict[str, Any]:
        """Delete a stored session. Deleting the *active* one first
        starts a fresh empty session under the same id, so the
        in-memory turn never points at a deleted file. Never raises."""
        try:
            store = getattr(self, "_session_store", None)
            if store is None:
                return {"ok": False, "error": "Session store unavailable"}
            active = getattr(self, "_active_text_session_id", DEFAULT_SESSION_ID)
            if session_id == active:
                # The active session can always be cleared, even before
                # its first save — the in-memory turn is the session.
                self._text_history = []
                self._compactor = TranscriptCompactor()
                self._session_restored = False
                self._session_saved_at = None
            elif not store.session_exists(session_id):
                return {"ok": False, "error": f"Unknown session {session_id!r}"}
            if store.delete_session(session_id):
                logger.info("Deleted text session %s", session_id)
                # The dashboard chat log must forget the deleted
                # conversation too, or it would keep showing (and
                # re-persisting) a chat the user just deleted.
                # Unstamped entries predate per-session stamping and
                # belong to "main".
                with self._lock:
                    self._logs = deque(
                        purge_session_log_entries(self._logs, session_id),
                        maxlen=300,
                    )
                    remaining = list(self._logs)
                self._persist_chat_log(force=True)
                self._broadcast({"type": "logs_reset", "logs": remaining})
                self._broadcast({"type": "sessions_changed"})
                return {"ok": True, "sessionId": session_id}
            return {"ok": False, "error": f"Unknown session {session_id!r}"}
        except Exception as exc:
            logger.exception("Text session delete failed")
            return {"ok": False, "error": str(exc)}

    def _compacted_history(self) -> List[Dict[str, str]]:
        """``prior_history`` for the next text-mode request: compact first
        (at most once per call — OpenClaw's request-boundary rule), then
        replay the checkpoint pair + the kept tail. Never raises — a
        compaction fault leaves the history untouched and the turn goes on.
        """
        compactor = getattr(self, "_compactor", None)
        if compactor is None:
            return list(self._text_history)
        try:
            if compactor.needs_compaction(self._text_history):
                tokens_before = compactor.history_tokens(self._text_history)
                self._dispatch_hook(
                    "session:compact:before",
                    {"tokensBefore": tokens_before, "messages": len(self._text_history)},
                )
                outcome = compactor.compact(self._text_history, self._summarize_history)
                if outcome["compacted"]:
                    self._text_history = outcome["history"]
                    # The checkpoint changed — persist it with the tail,
                    # so a restart rebuilds from the new summary.
                    self._persist_text_session()
                    logger.info(
                        "Compacted text history: %d messages -> %d kept, %d tokens -> %d (%s)",
                        outcome["droppedMessages"] + outcome["keptMessages"],
                        outcome["keptMessages"],
                        outcome["tokensBefore"],
                        outcome["tokensAfter"],
                        outcome["reason"],
                    )
                self._dispatch_hook(
                    "session:compact:after",
                    {
                        "compacted": outcome["compacted"],
                        "tokensBefore": outcome["tokensBefore"],
                        "tokensAfter": outcome["tokensAfter"],
                        "tokensSaved": outcome["tokensSaved"],
                        "droppedMessages": outcome["droppedMessages"],
                        "keptMessages": outcome["keptMessages"],
                        "qualityDegraded": outcome["qualityDegraded"],
                        "reason": outcome["reason"],
                    },
                )
            return compactor.replay_messages(self._text_history)
        except Exception:
            logger.exception("Text-history compaction failed; continuing with full history")
            return list(self._text_history)

    def _append_text_history(self, user_text: str, reply: str) -> None:
        """Append one exchange to the text history. The hard cap (24
        messages) is only a safety net — compaction at the next request
        boundary is the normal way history shrinks, so old turns become
        a summary instead of silently vanishing (the old ``[-8:]`` cut)."""
        self._text_history.append({"role": "user", "content": user_text})
        self._text_history.append({"role": "assistant", "content": reply})
        if len(self._text_history) > 24:
            self._text_history = self._text_history[-24:]
        # Persist the turn, so a restart keeps the conversation (and
        # the next boot restores it instead of starting empty).
        self._persist_text_session()

    # -- Voice auto-resume -------------------------------------------------
    # If voice was ON when the process died (self-update restart kills the
    # old instance), the next boot brings voice back by itself — the user
    # should not have to press Start Live again after every update
    # (asked 11 Dec 2026). An explicit stop/quit clears the flag, so a
    # deliberate stop stays stopped.
    def _voice_resume_path(self) -> str:
        return os.path.join(get_workspace_paths()["config_dir"], "voice_resume.json")

    def _set_voice_resume(self, on: bool) -> None:
        try:
            path = self._voice_resume_path()
            if on:
                os.makedirs(os.path.dirname(path), exist_ok=True)
                with open(path, "w", encoding="utf-8") as fh:
                    json.dump({"voiceOn": True, "updatedAt": time.time()}, fh)
            elif os.path.exists(path):
                os.remove(path)
        except Exception:
            pass

    def _voice_resume_wanted(self) -> bool:
        try:
            with open(self._voice_resume_path(), encoding="utf-8") as fh:
                return bool(json.load(fh).get("voiceOn"))
        except Exception:
            return False

    def _maybe_auto_resume_voice(self) -> None:
        if not self._voice_resume_wanted():
            return

        def _resume() -> None:
            # Wait for boot to settle instead of one 3s guess — a state
            # that is not idle yet must not silently drop the resume.
            for _ in range(15):
                time.sleep(1.0)
                if self.state in ("idle", "error"):
                    break
            else:
                self._append_log(
                    "System",
                    "Voice auto-resume skipped: agent not idle after boot.",
                    kind="error",
                )
                return
            self._append_log(
                "System",
                "Voice was on before restart — auto-starting voice session.",
                kind="system",
            )
            # allow_pc_audio = session-scoped PC mic+speakers; the
            # persisted Settings toggles stay exactly as X left them.
            result = self.start_session(allow_pc_audio=True)
            if not result.get("ok"):
                # One retry: mic/speaker can still be busy right after
                # boot. Only then give up so a missing key does not
                # retry forever on every boot.
                time.sleep(5.0)
                result = self.start_session(allow_pc_audio=True)
            if not result.get("ok"):
                self._set_voice_resume(False)
                self._append_log(
                    "System",
                    f"Voice auto-resume failed: {result.get('error', 'unknown')}",
                    kind="error",
                )

        threading.Thread(target=_resume, daemon=True, name="RoseVoiceResume").start()

    def start_session(self, client_id=None, allow_pc_audio: bool = False) -> Dict[str, Any]:
        with self._lock:
            return self._start_session_locked(client_id, allow_pc_audio=allow_pc_audio)

    def _start_session_locked(self, client_id, allow_pc_audio: bool = False) -> Dict[str, Any]:
        self._refresh_env_settings()
        # Dashboard tabs only — the HUD widget shares this WS server
        # but has no mic; picking it as owner starved the session.
        owner = self._pick_audio_owner(client_id)
        if owner is None and not allow_pc_audio:
            return {"ok": False, "error": "Start Live from a connected dashboard tab."}
        if self.state not in ("idle", "error") or (self._session_thread and self._session_thread.is_alive()):
            if self._audio_owner is owner and self.state not in ("idle", "error"):
                return {"ok": True, "state": self.state}
            return {"ok": False, "error": "Another session or task is active."}
        voice_provider = getattr(self.settings, "voice_provider", "gemini_live")
        if voice_provider == "openai_realtime":
            if not (self.settings.openai_api_key or "").strip():
                msg = ("OpenAI Realtime (Testing phase) needs an OpenAI API key — "
                       "add it in Settings → Voice, or switch voice back to Gemini Live.")
                self._append_log("System", msg, kind="error")
                self._broadcast({"type": "toast", "level": "warn", "message": msg})
                return {"ok": False, "error": msg}
            chosen_client = getattr(self, "openai_realtime_client", None) or self.live_client
        else:
            if not self.settings.api_key.strip():
                msg = "Add GEMINI_API_KEY in .env or save it in Settings."
                self._append_log("System", msg, kind="error")
                self._broadcast({"type": "toast", "level": "warn", "message": msg})
                return {"ok": False, "error": msg}
            chosen_client = getattr(self, "gemini_live_client", None) or self.live_client
        if chosen_client is not self.live_client:
            # Swap + rewire callbacks onto the chosen voice client. A
            # provider change mid-session applies at the next start.
            self.live_client = chosen_client
            self._wire_client()

        self._audio_owner = owner
        self._session_pc_audio = bool(allow_pc_audio)
        # An explicit start means "I want to talk": a mute left over
        # from an earlier session must not silently carry into this
        # one (it did — muted persisted across stop/start).
        if self.muted:
            self.muted = False
            self.audio_engine.set_muted(False)
            self._append_log("System", "Mic unmuted for the new voice session.", kind="system")
        self._mic_frames_sent = 0
        self._mic_frames_dropped = 0
        self._mic_peak_level = 0.0
        self._mic_diag_last_log = time.monotonic()
        self._new_voice_request()
        self.controller.reset_active_skills()
        self._local_speaker_failed = False
        self._set_state(
            "connecting",
            "Connecting to OpenAI Realtime (Testing phase)..."
            if voice_provider == "openai_realtime"
            else "Connecting to Gemini Live...",
        )
        audio_mode = self._start_audio_engine()
        # One explicit line naming the input path that actually won,
        # so a "sun nahi raha" report is answerable from the log.
        if audio_mode == "pc_mic":
            input_desc = f"PC mic ({self.audio_engine.active_input_label})"
        elif owner is not None:
            input_desc = "browser mic (dashboard tab)"
        else:
            input_desc = "NONE yet — open the dashboard so its browser mic can take over"
        self._append_log(
            "System",
            f"Voice input: {input_desc}.",
            kind="system",
        )
        self._broadcast_state()

        def run_loop():
            mem_ctx = self._build_agent_context()
            asyncio.run(self.live_client.run_session(self.settings, memory_context=mem_ctx))

        self._session_thread = threading.Thread(target=run_loop, daemon=True, name="RoseGeminiLiveThread")
        self._session_thread.start()
        self._set_voice_resume(True)
        self._dispatch_hook(
            "session:start",
            {"mode": "voice", "owner": "pc-audio" if allow_pc_audio else "dashboard"},
        )
        return {"ok": True}

    def _schedule_self_stop(self, farewell: bool = True) -> None:
        self._stop_after_turn = farewell
        if self._stop_timer:
            self._stop_timer.cancel()
        delay = 2.4 if farewell else 0.25
        self._stop_timer = threading.Timer(delay, self.stop_session)
        self._stop_timer.daemon = True
        self._stop_timer.start()

    def stop_session(self, preserve_error: bool = False) -> Dict[str, Any]:
        self.controller.approval.cancel()
        with self._lock:
            if self._task_cancel is not None:
                self._task_cancel.set()
                for task_id, *_rest in self._pending_tasks:
                    self.memory_store.update_task(task_id, "cancelled", "Removed before starting.")
                self._pending_tasks.clear()
                self._publish_tasks()
                self._set_state("acting", "Stopping after the current operation...")
                return {"ok": True, "stopping": True}
        self._set_voice_resume(False)
        self._audio_owner = None
        self._session_pc_audio = False
        self._reset_stream_logs()
        self._stop_after_turn = False
        if self._stop_timer:
            self._stop_timer.cancel()
            self._stop_timer = None
        self.live_client.stop()
        self.audio_engine.stop()
        self.wake_detector.reset()
        self.controller.hide_agent_banner()
        self._broadcast({"type": "audio_flush"})
        self.mic_amp = 0.0
        self.speaker_amp = 0.0
        if not (preserve_error and self.state == "error"):
            self._set_state("idle", "Tap arc core or press Ctrl+Alt+G to start")
        else:
            self._broadcast_state()
        # Back to idle: the PC mic listens for the wake word again
        # (mic mode only). A mic that won't open just logs it.
        self._start_wake_listening()
        self._trigger_consolidation_bg(reason="voice_session_end")
        self._dispatch_hook("session:end", {"mode": "voice"})
        return {"ok": True}

    def toggle_voice_from_hud(self) -> Dict[str, Any]:
        """Toggle Voice Mode ON/OFF directly from the floating 2D Rose HUD.

        Uses PC mic + local speakers for this session only
        (allow_pc_audio) so clicking Voice ON on the desktop HUD
        works immediately without browser mic permission — the
        persisted Settings toggles are not flipped.
        """
        if self.state not in ("idle", "error"):
            return self.stop_session()
        return self.start_session(allow_pc_audio=True)

    def toggle_mute(self) -> Dict[str, Any]:
        # Same lock as _on_wake_trigger's re-check: a mute cannot
        # slip between the trigger's check and its session start.
        with self._lock:
            self.muted = not self.muted
            self.audio_engine.set_muted(self.muted)
            muted = self.muted
        self._broadcast_state()
        return {"ok": True, "muted": muted}

    def send_text(self, text: str) -> Dict[str, Any]:
        self._refresh_env_settings()
        clean = (text or "").strip()
        if not clean:
            return {"ok": False, "error": "Empty message"}
        # OpenClaw's /new reset boundary (Run 76): a fresh text session,
        # handled locally — never sent to the LLM, never appended to the
        # old session's history. "/new <label>" names the new session.
        if clean.lower() == "/new" or clean.lower().startswith("/new "):
            label = clean[4:].strip() or None
            self._append_log("You", clean, kind="chat")
            res = self.new_text_session(label)
            if res.get("ok"):
                self._append_log(
                    "System",
                    f"New text session started ({res['sessionId']})"
                    + (f" — {label}" if label else "")
                    + ". Previous session saved; switch back from /sessions.",
                    kind="system",
                )
                return {"ok": True, "mode": "text_session", "sessionId": res["sessionId"]}
            self._append_log("System", f"Could not start a new session: {res.get('error')}", kind="error")
            return {"ok": False, "error": res.get("error")}
        mode = (
            "gemini_live"
            if self.live_client.is_connected
            else (str(getattr(self.settings, "non_voice_provider", "mercury") or "mercury").strip().lower() or "mercury")
        )
        self._dispatch_hook("message:received", {"text": clean, "mode": mode})
        if self.live_client.is_connected:
            self._new_voice_request()
            self._append_log("You", clean, kind="chat")
            self.live_client.send_text_prompt_threadsafe(clean)
            return {"ok": True, "mode": "gemini_live"}
        if self.state == "connecting":
            return {"ok": False, "error": "Wait for the live session to connect before sending text."}
        # OpenClaw session.reset (Run 77): a stale text session rolls
        # over to a fresh id before this message is processed — only
        # here, on the Mercury/provider text path (live-voice messages
        # never touch the text session, so they never roll it over),
        # never mid-turn, and never on a system event.
        self._maybe_rollover_text_session()
        non_voice = str(getattr(self.settings, "non_voice_provider", "mercury") or "mercury").strip().lower()
        text_provider = normalize_text_provider(non_voice)
        if text_provider and text_provider != "mercury":
            # Generic OpenAI-compatible route (Gemini text / OpenAI /
            # OpenRouter / custom): full PC tool loop, fallback to the
            # Mercury/Gemini defaults with a notice if it fails.
            resolved = resolve_text_provider(self.settings, text_provider)
            if resolved.missing() and not fallback_candidates(
                self.settings, text_provider
            ):
                return {"ok": False, "error": resolved.missing()}
            return self._run_text_task(clean, text_provider)
        if non_voice and non_voice != "mercury":
            # CLI / orchestrator routes keep their existing path.
            return self._run_provider_chat_task(clean, non_voice)
        if not self.settings.use_inception_for_non_voice or not self.settings.inception_api_key.strip():
            # Mercury is the chosen default and it is off/unconfigured:
            # say so (old behaviour) instead of silently switching brain.
            # Fallback is for a chosen provider FAILING, not for quietly
            # replacing an unconfigured default.
            return {"ok": False, "error": "Enable Mercury or choose another Non-Voice provider (Gemini, OpenAI, OpenRouter, Custom, OpenCode CLI, Codex Auth) in Settings → Model & API."}
        return self._run_inception_task(clean)

    def _run_provider_chat_task(self, text: str, provider_key: str) -> Dict[str, Any]:
        self._refresh_env_settings()
        pref = "gemini" if provider_key == "gemini_flash" else provider_key
        with self._lock:
            if self._audio_owner is not None:
                return {"ok": False, "error": "A voice session owns the desktop."}
            task_id = self.memory_store.create_task(text)
            self._append_log("You", text, kind="chat")
            self._publish_tasks()
            self._set_state("acting", f"Running via {provider_key}...")

        def run_bg():
            try:
                self.memory_store.update_task(task_id, "running")
                self._publish_tasks()
                mem_ctx = self._build_agent_context(text, include_rag=True)
                prompt = f"{text}\n\nMemory context:\n{mem_ctx}" if mem_ctx else text
                sub = self.intelligence.orchestrator.run_subtask(
                    "deep_analysis",
                    prompt,
                    lambda t: {"text": "", "confidence": 0.0},
                    use_llm=True,
                    retries=1,
                    preferred_provider=pref,
                    system_msg="You are Rose, a concise helpful AI PC assistant. Always match the user's language (English by default, or Hindi/Hinglish when the user speaks it).",
                )
                used = str(sub.get("provider") or provider_key)
                res_obj = sub.get("result") if isinstance(sub.get("result"), dict) else {}
                reply = str(res_obj.get("text") or res_obj.get("output") or res_obj.get("summary") or "").strip()
                if not sub.get("ok") or not reply or used.startswith("local_heuristic"):
                    err = sub.get("error") or f"Provider '{provider_key}' returned no response (check key/CLI auth)."
                    self.memory_store.update_task(task_id, "failed", str(err))
                    self._append_log("System", str(err), kind="error")
                else:
                    self.memory_store.update_task(task_id, "answered", reply[:1000])
                    self._append_log(f"Rose ({used})", reply, kind="chat")
                    self._dispatch_hook(
                        "message:replied", {"reply": reply, "mode": provider_key}, background=True
                    )
                    self._record_exchange(text, reply, f"provider:{used}", "chat_batch")
            except Exception as exc:
                self.memory_store.update_task(task_id, "failed", str(exc))
                self._append_log("System", f"{provider_key} error: {exc}", kind="error")
            finally:
                self._publish_tasks()
                if self._audio_owner is None:
                    self._set_state("idle", "Ready")

        threading.Thread(target=run_bg, daemon=True, name=f"RoseProviderChat-{task_id}").start()
        return {"ok": True, "mode": provider_key, "id": task_id}

    def _publish_tasks(self):
        self._broadcast({"type": "tasks", "tasks": self.memory_store.list_tasks()})

    def cancel_queued_task(self, task_id: int):
        with self._lock:
            for item in list(self._pending_tasks):
                if item[0] == task_id:
                    self._pending_tasks.remove(item)
                    self.memory_store.update_task(task_id, "cancelled", "Removed before starting.")
                    self._publish_tasks()
                    return {"ok": True}
        return {"ok": False, "error": "Task is no longer queued."}

    def _run_inception_task(self, text: str) -> Dict[str, Any]:
        return self._run_text_task(text, "mercury")

    def _run_text_task(self, text: str, provider_id: str) -> Dict[str, Any]:
        """Queued non-voice task on a generic-route provider (Mercury by
        default; Gemini text / OpenAI / OpenRouter / custom when chosen).
        Same queue, cancel, tool tracking and history for every provider;
        a provider failure falls back inside _run_text_brain with a
        visible notice."""
        self._refresh_env_settings()
        self._append_log("You", text, kind="chat")
        provider_id = normalize_text_provider(provider_id) or "mercury"
        display = (
            "Mercury" if provider_id == "mercury"
            else TEXT_PROVIDER_PRESETS[provider_id].label
        )
        if provider_id == "mercury" and (
            not self.settings.use_inception_for_non_voice
            or not self.settings.inception_api_key.strip()
        ):
            msg = "Voice is OFF — add INCEPTION_API_KEY in .env or click Start Live."
            self._append_log("System", msg, kind="system")
            self._broadcast({"type": "toast", "level": "warn", "message": msg})
            return {"ok": False, "error": msg}

        with self._lock:
            if self._audio_owner is not None:
                return {"ok": False, "error": "A voice session owns the desktop."}
            if self._task_cancel is not None and self._task_cancel.is_set():
                return {"ok": False, "error": "Task is stopping. Try again when idle."}
            if len(self._pending_tasks) >= 8:
                return {"ok": False, "error": "Task queue is full."}
            task_id = self.memory_store.create_task(text)
            if self._task_cancel is not None:
                self._pending_tasks.append((task_id, text, provider_id))
                self._publish_tasks()
                self._append_log("Task", f"Queued at position {len(self._pending_tasks)}", kind="system")
                return {"ok": True, "mode": provider_id, "id": task_id, "queued": len(self._pending_tasks)}
            cancel = threading.Event()
            self._task_cancel = cancel
            self._set_state("acting", f"{display} task in progress")

        def run_one(run_id, text, run_provider_id):
            run_display = (
                "Mercury" if run_provider_id == "mercury"
                else TEXT_PROVIDER_PRESETS[run_provider_id].label
            )
            click_attempts = ClickAttempts()
            try:
                self.memory_store.update_task(run_id, "running")
                self._publish_tasks()
                self.controller.reset_active_skills()
                mem_ctx = self._build_agent_context(text, include_rag=True)
                try:
                    matched_skills = self.intelligence.skills.match(text, limit=2)
                    if matched_skills:
                        parts = []
                        for sk, _score in matched_skills:
                            parts.append(f"### Active Skill: {sk.name}\n{sk.read_body()}")
                            self.controller._activated_skills.add(sk.name)
                        mem_ctx = (mem_ctx + "\n\nMatched On-Demand Skills:\n" + "\n\n".join(parts)).strip()
                except Exception:
                    pass

                def on_tool(name: str, args: dict):
                    if cancel.is_set():
                        raise InterruptedError("Task stopped")
                    self._set_state("acting", f"Running {name}")
                    res, cmd_preview, duration_ms, stdout, stderr, exit_code = self._run_tracked_tool(run_display, name, args, click_attempts)
                    outcome = "failed" if not res.get("ok") else ("verified" if res.get("verified") else "returned")
                    step_output = (stdout or stderr or res.get("failureReason") or res.get("error") or "").strip()
                    self.memory_store.add_task_step(
                        run_id,
                        name,
                        outcome,
                        command=cmd_preview or None,
                        output=step_output or None,
                        exit_code=exit_code,
                        duration_ms=duration_ms,
                    )
                    self._publish_tasks()
                    if res.get("declined"):
                        raise InterruptedError(res.get("error", "Action was not approved"))
                    status = "✓" if res.get("ok") else "✗"
                    detail = ""
                    if name == "run_powershell":
                        detail = f" (exit {exit_code if exit_code is not None else '?'}, {duration_ms}ms)"
                    elif not res.get("ok") and res.get("error"):
                        detail = f" {res.get('error')}"
                    self._append_log("Action", f"{status} {name}{detail}", kind="action")
                    if name in ("save_memory", "delete_memory", "create_reminder_or_cron", "delete_reminder", "delete_cron_job", "update_reminder", "run_reminder", "set_user_profile"):
                        self._broadcast({"type": "data_changed"})
                    return res

                reply, used_provider = self._run_text_brain(
                    run_provider_id,
                    user_prompt=text,
                    on_tool_call=on_tool,
                    memory_context=mem_ctx,
                    prior_history=self._compacted_history(),
                    cancelled=cancel.is_set,
                    declarations=self.controller.get_tool_declarations(),
                )
                if cancel.is_set():
                    raise InterruptedError("Task stopped")
                used_display = (
                    "Mercury" if used_provider == "mercury"
                    else TEXT_PROVIDER_PRESETS[used_provider].label
                )
                self._append_text_history(text, reply)
                self._append_log(f"Rose ({used_display})", reply, kind="chat")
                self._dispatch_hook(
                    "message:replied", {"reply": reply, "mode": used_provider}, background=True
                )
                self.memory_store.update_task(run_id, "answered", reply)
                if getattr(self, "intelligence", None) is not None:
                    self.intelligence.observe(source=f"{used_provider}_task", content=text, success=True)
                self._record_exchange(text, reply, used_provider, f"{used_provider}_batch")
            except InterruptedError as e:
                self.memory_store.update_task(run_id, "cancelled", str(e))
                self._append_log("Task", "Stopped. Previously completed actions remain in effect.", kind="system")
            except Exception as e:
                self.memory_store.update_task(run_id, "failed", type(e).__name__)
                self._append_log(f"{run_display} Error", str(e), kind="error")

        def worker():
            current = (task_id, text, provider_id)
            while True:
                run_one(*current)
                with self._lock:
                    self._publish_tasks()
                    if not cancel.is_set() and self._pending_tasks:
                        current = self._pending_tasks.popleft()
                        continue
                    self._task_cancel = None
                    if not self.live_client.is_connected:
                        self._set_state("idle", "Tap arc core or press Ctrl+Alt+G to start")
                    return

        threading.Thread(target=worker, daemon=True, name="RoseTextThread").start()
        return {"ok": True, "mode": provider_id, "id": task_id, "queued": 0}

    def _on_cron_triggered(self, job: dict) -> None:
        title = job.get("title", "Reminder")
        instr = job.get("instruction", "")
        auto_exec = bool(job.get("auto_execute"))
        action_type = str(job.get("action_type", "agent") or "agent")
        action_target = str(job.get("action_target", "") or "")

        if not auto_exec:
            self._broadcast({"type": "toast", "level": "info", "message": f"Reminder — {title}: {instr}"})
            outcome = "Reminder triggered"
        elif action_type == "macro" and action_target:
            result = self.macro_recorder.replay_macro(action_target)
            outcome = "Macro executed" if result.get("ok") else f"Macro failed ({'; '.join(result.get('errors') or [])[:80]})"
        elif action_type in ("open_app", "open_url", "control_volume", "media_control"):
            if action_type == "open_app":
                arg_key = "app"
            elif action_type == "open_url":
                arg_key = "url"
            else:
                arg_key = "action"
            if action_target:
                result, _, _, _, _, _ = self._run_tracked_tool("Cron", action_type, {arg_key: action_target})
            else:
                result = {}
            outcome = "Action executed" if result.get("ok") else "Action failed"
        elif self.live_client.is_connected:
            self.live_client.send_text_prompt_threadsafe(f"[Scheduled task] {title}: {instr}")
            outcome = "Sent to live session"
        else:
            cron_provider = self._chosen_text_provider_id() or "mercury"
            result = self._run_text_task(
                f"[Scheduled task] {title}: {instr}", cron_provider
            )
            outcome = "Submitted to Mercury" if result.get("ok") else "Submission failed"
        self.memory_store.record_cron_run(job["id"], outcome)
        # Run 87: outcome event (Run 85 limitation (46) fixed) — the
        # record point is the only place the REAL outcome is known:
        # ``triggered`` fired when on_trigger returned, so a macro
        # that errored or a Mercury submission that was refused still
        # looked like a success. ``completed`` carries the outcome
        # just recorded in cron_runs (``ok`` + label, never the
        # instruction text — same sanitized payload discipline as
        # Runs 85/86). Fire-and-forget, after the record, so a slow
        # hook can never delay the scheduler thread; _dispatch_hook
        # already swallows a failing registry. A manual run (Run 89)
        # tags the event so a hook can tell a test-fire from a
        # scheduled one — the flag rides on the job dict the scheduler
        # passed to on_trigger, and is absent on scheduled fires.
        completed_extra = {"manual": True} if job.get("manual_run") else {}
        self._dispatch_hook(
            CRON_JOB_COMPLETED,
            job_event_payload(
                job,
                ok=classify_trigger_outcome(outcome),
                outcome=outcome,
                **completed_extra,
            ),
            background=True,
        )
        ws_info = getattr(self, "workspace_info", None)
        ws_root = ws_info.get("root") if isinstance(ws_info, dict) else None
        append_cron_history_file(
            {"jobId": job.get("id"), "title": title, "instruction": instr, "outcome": outcome},
            root=ws_root,
        )
        self._append_log("Reminder/Cron", f"{title}: {instr} ({outcome})", kind="reminder")
        self._broadcast({"type": "data_changed"})

    def _on_cron_permanent_failure(self, job: dict, category, attempts: int) -> None:
        """Owner alert when a cron job fails for good (Run 81).

        Runs on the scheduler thread, so it only broadcasts a toast and
        appends a dashboard log line — the same two channels a fired
        reminder already uses. ``category`` is the retry classifier's
        label (``rate_limit``/``network``/...) or ``None`` for a permanent
        error; ``attempts`` counts the original fire plus its retries.
        """
        title = job.get("title", "Reminder")
        reason = f" ({category})" if category else ""
        msg = f"Reminder failed{reason} after {attempts} attempt(s) — {title}. Check the job in the dashboard."
        try:
            self._broadcast({"type": "toast", "level": "error", "message": msg})
        except Exception:
            pass
        try:
            self._append_log("Reminder/Cron", msg, kind="reminder")
        except Exception:
            pass
        try:
            self._broadcast({"type": "data_changed"})
        except Exception:
            pass

    def _telegram_status_summary(self) -> str:
        t = self.get_telemetry()
        ov = self.multi_agent.get_overview()
        active_runs = sum(1 for r in (ov.get("runs") or []) if r.get("status") in ("RUNNING", "QUEUED"))
        return (
            f"Rose PC Status ({self.state}):\n"
            f"• CPU: {t.get('cpuPercent', 0)}% | RAM: {t.get('ramUsedGB', 0)}/{t.get('ramTotalGB', 0)} GB ({t.get('ramPercent', 0)}%)\n"
            f"• Window: {t.get('activeWindow', 'Desktop')}\n"
            f"• Active Agent Swarms: {active_runs}\n"
            f"• MCP Tools: {self.mcp_manager.list_servers().get('totalTools', 0)}"
        )

    def _telegram_screenshot_bytes(self) -> Optional[bytes]:
        b64 = self.controller.capture_screenshot_base64(max_width=1440, quality=80)
        if not b64:
            return None
        try:
            import base64 as _b64
            return _b64.b64decode(b64)
        except Exception:
            return None

    def _telegram_session_command(self, action: str, label: Optional[str] = None) -> str:
        """Telegram /new + /sessions (Run 76, OpenClaw sessionId model).
        Returns the reply text; never raises."""
        try:
            if action == "new":
                res = self.new_text_session(label)
                if res.get("ok"):
                    return (
                        f"New chat session started ({res['sessionId']})"
                        + (f" — {label}" if label else "")
                        + ". Previous session saved; see /sessions."
                    )
                return f"Could not start a new session: {res.get('error')}"
            if action == "list":
                data = self.list_text_sessions()
                sessions = data.get("sessions") or []
                if not sessions:
                    return "No saved chat sessions yet."
                lines = ["Saved chat sessions:"]
                for entry in sessions:
                    mark = "● " if entry.get("active") else "○ "
                    name = entry.get("label") or entry.get("sessionId")
                    lines.append(
                        f"{mark}{name} — {entry.get('messages', 0)} messages"
                        + (f", {entry.get('compactions', 0)} compactions" if entry.get("compactions") else "")
                    )
                lines.append("Start fresh with /new [label].")
                return "\n".join(lines)
            return f"Unknown session command: {action}"
        except Exception as exc:
            return f"Session command failed: {exc}"

    # ------------------------------------------------------ Agent Link
    def _agent_link_hello(self) -> Dict[str, Any]:
        tailscale = self.agent_link.status().get("tailscale") or {}
        version = ""
        try:
            from src.core import self_update as _self_update

            version = str(_self_update.version(REPO_ROOT).get("currentCommit") or "")
        except Exception:
            version = ""
        return {
            "name": "Rose",
            "device": tailscale.get("name") or os.environ.get("COMPUTERNAME", ""),
            "dnsName": tailscale.get("dnsName", ""),
            "version": version,
            "capabilities": ["hello", "status", "message", "task"],
        }

    def _agent_link_status(self) -> Dict[str, Any]:
        # Blind/safe fields only — no secrets, no vault, no file data.
        try:
            runs = (self.multi_agent.get_overview() or {}).get("runs") or []
            active = sum(1 for r in runs if r.get("status") in ("RUNNING", "QUEUED"))
        except Exception:
            active = 0
        return {
            "state": self.state,
            "voiceOn": bool(self.live_client.is_connected),
            "muted": bool(self.muted),
            "busy": self.state not in ("idle", "error") or active > 0,
            "activeWorkers": active,
            "uptimeSeconds": int(time.time() - getattr(self, "_boot_time", time.time())),
        }

    def _agent_link_event(self, event: Dict[str, Any]) -> None:
        """Dashboard visibility for remote activity — log + toast, so
        X is never surprised by another agent talking to Rose."""
        kind = str(event.get("kind") or "")
        peer = str(event.get("peer") or "unknown-agent")
        if kind == "auth_failed":
            self._append_log(
                "Agent Link",
                f"Rejected a connection from {event.get('ip', '?')} — wrong or missing pairing token "
                f"({event.get('fails', 1)} failed attempt(s) in the last minute).",
                kind="system",
            )
            return
        if kind in ("connected", "hello"):
            self._append_log("Agent Link", f"{peer} connected from {event.get('ip', '?')}.", kind="system")
            if kind == "connected":
                self._broadcast({"type": "toast", "level": "info", "message": f"Agent Link: {peer} connected"})
            self._broadcast({"type": "agent_link_changed"})
            return
        if kind in ("message", "task"):
            preview = str(event.get("text") or "")[:300]
            self._append_log(f"Agent Link · {peer}", preview, kind="chat")
            self._broadcast({
                "type": "toast",
                "level": "info",
                "message": f"Agent Link: {peer} sent a {kind}",
            })
            self._broadcast({"type": "agent_link_changed"})

    def _agent_link_execute(self, peer: str, text: str, kind: str) -> str:
        """Run a peer agent's message/task through the normal text
        agent path (same machinery + approvals as Telegram/dashboard).
        Blocking — AgentLinkService calls this on a worker thread."""
        self._maybe_rollover_text_session()
        framed = (
            f"[Agent Link {kind} from agent '{peer}' — another of the user's agents "
            f"on his Tailscale network. Reply to that agent; the user can see this "
            f"exchange in the dashboard.]\n{text}"
        )
        provider_id = self._sync_text_provider_id()
        if not provider_id:
            res = self.multi_agent.run(framed, mode="auto", background=False)
            reply = str((res.get("result") or {}).get("voiceSummary") or f"Status: {res.get('status')}")
            self._append_log("Rose (Agent Link)", reply, kind="chat")
            return reply
        mem_ctx = self._build_agent_context(text)
        reply, _used = self._run_text_brain(
            provider_id,
            user_prompt=framed,
            on_tool_call=lambda name, args: self._run_tracked_tool("AgentLink", name, args)[0],
            memory_context=mem_ctx,
            prior_history=self._compacted_history(),
            declarations=self.controller.get_tool_declarations(),
        )
        self._append_log("Rose (Agent Link)", reply, kind="chat")
        self._record_exchange(text, reply, f"agent-link:{peer}", "agent_link_batch")
        return reply

    def regenerate_agent_link_token(self) -> Dict[str, Any]:
        """New pairing token; the old one stops working immediately.
        Returned once for the dashboard to show — never stored in
        plaintext (settings secrets are DPAPI-sealed on save)."""
        token = generate_pairing_token()
        updated = PcSettings.from_dict({**self.settings.to_dict(), "agent_link_token": token})
        self.save_settings(updated)
        self._append_log(
            "Agent Link",
            "Pairing token regenerated. The old token no longer works.",
            kind="system",
        )
        return {"ok": True, "token": token, "agentLink": self.agent_link.status()}

    def _telegram_execute_prompt(self, prompt: str) -> str:
        # OpenClaw session.reset (Run 77): same rollover check as the
        # dashboard text path — a stale session starts fresh before
        # this prompt is answered.
        self._maybe_rollover_text_session()
        provider_id = self._sync_text_provider_id()
        if not provider_id:
            res = self.multi_agent.run(prompt, mode="auto", background=False)
            return str((res.get("result") or {}).get("voiceSummary") or f"Status: {res.get('status')}")
        try:
            mem_ctx = self._build_agent_context(prompt)
            reply, _used = self._run_text_brain(
                provider_id,
                user_prompt=prompt,
                on_tool_call=lambda name, args: self._run_tracked_tool("Telegram", name, args)[0],
                memory_context=mem_ctx,
                prior_history=self._compacted_history(),
                declarations=self.controller.get_tool_declarations(),
            )
            self._append_log("Rose (Telegram)", reply, kind="chat")
            self._record_exchange(prompt, reply, "telegram", "telegram_batch")
            return reply
        except Exception as exc:
            return f"Error executing task: {exc}"

    def _telegram_execute_battle(self, goal: str) -> str:
        try:
            rec = self.multi_agent.run(goal, mode="multi_model", background=False)
            battle = (rec.get("result") or {}).get("battle") or {}
            winner = battle.get("winnerProvider") or "N/A"
            summary = battle.get("summary") or (rec.get("result") or {}).get("voiceSummary") or rec.get("status")
            return f"Provider Battle Winner: {winner}\n{summary}"
        except Exception as exc:
            return f"Battle error: {exc}"


def make_http_handler(backend: RosePcBackend):
    class RoseHttpHandler(SimpleHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def _send_cors(self) -> None:
            origin = self.headers.get("Origin")
            if origin in dashboard_origins(backend.http_port):
                self.send_header("Access-Control-Allow-Origin", origin)
                self.send_header("Vary", "Origin")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, DELETE, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type, X-Execution-Session")

        def _send_json(self, code: int, payload: Any) -> None:
            body = json.dumps(payload).encode("utf-8")
            self.send_response(code)
            self._send_cors()
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _read_json_body(self) -> Dict[str, Any]:
            raw_length = self.headers.get("Content-Length", "0") or "0"
            try:
                length = int(raw_length)
            except ValueError:
                raise ValueError("Invalid Content-Length")
            if length < 0:
                raise ValueError("Invalid Content-Length")
            if length > MAX_HTTP_BODY_BYTES:
                raise ValueError("Request body too large")
            if length <= 0:
                return {}
            raw = self.rfile.read(length)
            return json.loads(raw.decode("utf-8"))

        def parse_request(self):
            if not super().parse_request():
                return False
            hosts = {f"{host}:{backend.http_port}" for host in ("127.0.0.1", "localhost")}
            origin = self.headers.get("Origin")
            # One narrow exception: the Rose Chrome extension's service
            # worker POSTs detected sign-ins to the save-prompt endpoint
            # (Origin: chrome-extension://<id>). A website cannot forge
            # that Origin, the Host must still be loopback, and saving
            # still needs the human to click Save in the dashboard.
            extension_save_prompt = (
                self.command == "POST"
                and urllib.parse.urlparse(self.path).path == "/api/vault/save-prompt"
                and str(origin or "").startswith("chrome-extension://")
            )
            if self.headers.get("Host") not in hosts or (
                not extension_save_prompt
                and (
                    (origin is not None and origin not in dashboard_origins(backend.http_port))
                    or self.headers.get("Sec-Fetch-Site") == "cross-site" and origin not in dashboard_origins(backend.http_port)
                )
            ):
                self.send_error(403)
                return False
            return True

        def do_OPTIONS(self) -> None:
            self.send_response(HTTPStatus.NO_CONTENT)
            self._send_cors()
            self.end_headers()

        def _execution_request(self, path, body=None):
            service = getattr(backend, "execution", None)
            if service is None:
                self._send_json(503, {"error": "Execution service is unavailable"})
                return
            try:
                result = service.request(path, self.headers.get("X-Execution-Session", ""), body)
            except ValueError as exc:
                self._send_json(400, {"error": str(exc)})
                return
            self._send_json(202 if path == "/api/execution" and body is not None else 200, result)

        def do_GET(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            if path == "/api/execution":
                self._execution_request(path)
                return

            if path == "/api/health":
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "app": "rose-pc-web",
                        "wsPort": backend.ws_port,
                        "repoRoot": str(REPO_ROOT),
                        "pid": os.getpid(),
                        "hasGeminiKey": bool((backend.settings.api_key or "").strip()),
                    },
                )
                return
            if path == "/api/state":
                self._send_json(200, backend.get_snapshot())
                return
            if path == "/api/settings":
                self._send_json(200, public_settings(backend.settings))
                return
            if path == "/api/telemetry":
                self._send_json(200, backend.get_telemetry())
                return
            if path == "/api/audio/devices":
                self._send_json(200, list_audio_devices())
                return
            if path == "/api/extension/status":
                self._send_json(200, backend.extension_bridge.status())
                return
            if path == "/api/agents":
                qs = urllib.parse.parse_qs(parsed.query)
                intent = (qs.get("intent") or [""])[0]
                ttype = (qs.get("taskType") or ["auto"])[0]
                self._send_json(
                    200,
                    agent_caller.discover_pc_agents(
                        intent=intent,
                        task_type=ttype,
                        include_windows=True,
                        include_sessions=True,
                        open_windows=backend.controller.list_open_windows(),
                    ),
                )
                return
            if path == "/api/memories":
                qs = urllib.parse.parse_qs(parsed.query)
                q = (qs.get("q") or [""])[0].strip()
                items = (
                    backend.memory_store.search_memories(q)
                    if q
                    else backend.memory_store.list_recent_memories(50)
                )
                self._send_json(200, {"items": items})
                return
            if path == "/api/cron":
                items = backend.memory_store.list_cron_jobs(include_disabled=True)
                self._send_json(200, {"items": items})
                return
            if path.startswith("/api/cron/runs/"):
                # Run 91 — queued manual run status (OpenClaw
                # waitForManualRun): the dashboard polls this after
                # POST /api/cron/<id>/run returns a runId. The record
                # carries no instruction text — only the run result
                # shape (ok/ran/reason/jobId). Run 92 made the
                # records durable: finished and interrupted runs
                # survive a restart, so unknown now covers only a bad
                # id and a record lost to the finished-records cap;
                # the dashboard reports that as "run no longer
                # tracked", never as still queued.
                run_id = urllib.parse.unquote(path[len("/api/cron/runs/"):])
                if not run_id or "/" in run_id:
                    self._send_json(400, {"ok": False, "error": "Invalid run ID"})
                    return
                record = backend.cron_scheduler.get_manual_run(run_id)
                if record is None:
                    self._send_json(404, {"ok": False, "error": "Run not found"})
                    return
                self._send_json(200, {"ok": True, "run": record})
                return
            if path == "/api/cron/queues":
                # Run 96 — batched manual-run queue state for every
                # job with a firing or waiting run (OpenClaw has no
                # such read at all — see Run 94/95). One GET replaces
                # the badge sweep's one-GET-per-job (Run 95 limitation
                # (73)): {"ok": true, "queues": {jobId: {jobId,
                # runningRunId, queued: [...]}}} — a firing-only job
                # appears too (Run 98: its card badge says "Running…"),
                # so the dashboard drops a badge only for a job
                # missing from the map.
                queues = backend.cron_scheduler.get_all_manual_queues()
                self._send_json(200, {"ok": True, "queues": queues})
                return
            if path.startswith("/api/cron/") and path.endswith("/queue"):
                # Run 94 — per-job manual-run queue state (OpenClaw
                # has no such read: its queuedManualRuns map is
                # keyed by run id with no per-job view). The
                # dashboard can ask how many runs wait for a job
                # without knowing any run id; the record endpoint
                # above answers the same for one known run.
                try:
                    jid = int(path[len("/api/cron/") : -len("/queue")].strip("/"))
                except ValueError:
                    self._send_json(400, {"ok": False, "error": "Invalid job ID"})
                    return
                summary = backend.cron_scheduler.get_job_manual_queue(jid)
                if summary is None:
                    self._send_json(404, {"ok": False, "error": "Job not found"})
                    return
                self._send_json(200, {"ok": True, "queue": summary})
                return
            if path == "/api/intelligence/overview":
                qs = urllib.parse.parse_qs(parsed.query)
                q = (qs.get("q") or [""])[0]
                proj = (qs.get("project") or [""])[0]
                self._send_json(200, backend.intelligence.get_overview(query=q, project=proj))
                return
            if path == "/api/intelligence/export":
                payload = backend.intelligence.export_all_data()
                try:
                    saved_file = export_full_intelligence_file(payload, root=backend.workspace_info.get("root"))
                    payload["savedExportPath"] = saved_file
                except Exception:
                    pass
                self._send_json(200, payload)
                return
            if path == "/api/intelligence/plan_goal":
                qs = urllib.parse.parse_qs(parsed.query)
                plan_id = (qs.get("id") or [""])[0]
                res = backend.get_goal_plan(plan_id)
                self._send_json(200 if res.get("ok") else 404, res)
                return
            if path == "/api/intelligence/plan_goals":
                # Run 28: the dashboard's Goal Plans panel lists the recent
                # plans (newest first, report stripped) so awaiting_approval
                # plans survive a page reload — a single-plan GET alone
                # could only show ids the tab already knew.
                self._send_json(200, backend.list_goal_plans())
                return
            if path == "/api/workspace":
                self._send_json(200, backend.workspace_info)
                return
            if path == "/api/projects":
                qs = urllib.parse.parse_qs(parsed.query)
                q = (qs.get("q") or [""])[0]
                ext = (qs.get("external") or ["1"])[0] != "0"
                if ext:
                    backend.intelligence.projects.discover_external_sessions(sync_into_db=True)
                self._send_json(
                    200,
                    {
                        "projects": backend.intelligence.projects.list_projects(query=q, limit=25),
                        "codingSessions": backend.intelligence.projects.list_sessions(limit=30),
                    },
                )
                return
            if path == "/api/vault":
                qs = urllib.parse.parse_qs(parsed.query)
                q = (qs.get("q") or [""])[0]
                self._send_json(
                    200,
                    {
                        "entries": backend.vault.list_entries_blind(q),
                        "neverSites": backend.vault.list_never_sites(),
                    },
                )
                return
            if path == "/api/commands":
                backend._ensure_commands()
                with backend._lock:
                    self._send_json(200, {"commands": list(backend._commands)})
                return
            if path == "/api/multi-agent":
                self._send_json(200, backend.multi_agent.get_overview())
                return
            if path == "/api/models/providers":
                qs = urllib.parse.parse_qs(parsed.query)
                force = (qs.get("refresh") or ["0"])[0] in ("1", "true", "yes")
                self._send_json(200, {"ok": True, **backend.get_provider_models_status(force=force)})
                return
            if path == "/api/mcp/servers":
                self._send_json(200, {"ok": True, **backend.mcp_manager.list_servers()})
                return
            if path == "/api/macros":
                self._send_json(200, {"ok": True, **backend.macro_recorder.list_macros()})
                return
            if path == "/api/rag/status":
                self._send_json(200, backend.rag_index.status())
                return
            if path == "/api/rag/search":
                qs = urllib.parse.parse_qs(parsed.query)
                q = (qs.get("q") or [""])[0]
                root = (qs.get("root") or [""])[0] or None
                self._send_json(200, backend.rag_index.search(q, root=root))
                return
            if path == "/api/telegram/status":
                self._send_json(200, {"ok": True, **backend.telegram_bridge.status()})
                return
            if path == "/api/agent-link":
                # Dashboard Settings → Agent Link. Localhost-only like
                # every /api route; status never contains the token.
                # ?refresh=1 re-detects Tailscale (page open / button).
                qs = urllib.parse.parse_qs(parsed.query)
                if (qs.get("refresh") or ["0"])[0] in ("1", "true", "yes"):
                    backend.agent_link.refresh_tailscale()
                    threading.Thread(
                        target=backend.agent_link.sync, daemon=True, name="RoseAgentLinkSync"
                    ).start()
                self._send_json(200, {"ok": True, "agentLink": backend.agent_link.status()})
                return
            if path == "/api/memory-files":
                self._send_json(200, backend.consolidator.read_files())
                return
            if path == "/api/sessions":
                # Run 76 (OpenClaw sessionId model): the dashboard's
                # Sessions list reads the stored-session inventory here
                # — the same list list_text_sessions() returns to
                # Python callers, with the active session flagged.
                self._send_json(200, backend.list_text_sessions())
                return
            if path == "/api/update":
                # Dashboard Settings → About & Updates + update dot.
                # version() is instant/offline; updateAvailable comes
                # from the startup check (absent until it has run, so
                # the dot only shows when an update is really known).
                from src.core import self_update as _self_update

                info = dict(_self_update.version())
                known = getattr(backend, "_update_info", None) or {}
                info["updateAvailable"] = bool(known.get("updateAvailable"))
                info["behindBy"] = known.get("behindBy") or 0
                info["incomingCommits"] = known.get("incomingCommits") or []
                self._send_json(200, info)
                return
            if path == "/api/skills":
                # Run 75 (OpenClaw gateway inventory): the dashboard's
                # Skills panel reads the installed catalog here — the
                # same summaries/errors/stats list_skills() already
                # returned to Python callers since Run 70.
                self._send_json(200, backend.intelligence.list_skills())
                return
            if path == "/api/hooks":
                # Run 75 (OpenClaw `hooks list`): the dashboard's Hooks
                # panel reads the installed hook inventory here — the
                # same summaries/errors/stats list_hooks() already
                # returned to Python callers since Run 71.
                self._send_json(200, backend.list_hooks())
                return
            if path == "/desktop-hud":
                html = build_desktop_hud_html(backend.http_port, backend.ws_port).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(html)))
                self.end_headers()
                self.wfile.write(html)
                return
            if path.startswith("/avatar-2d/"):
                rel = urllib.parse.unquote(path[len("/avatar-2d/"):].lstrip("/")) or "Rose.html"
                cand = os.path.abspath(os.path.join(AVATAR_2D_DIR, rel))
                root_abs = os.path.abspath(AVATAR_2D_DIR)
                try:
                    inside = os.path.commonpath([cand, root_abs]) == root_abs
                except ValueError:
                    inside = False
                if not inside or not os.path.isfile(cand):
                    self.send_error(404, "Not found")
                    return
                ctype, _ = mimetypes.guess_type(cand)
                if cand.endswith(".html"):
                    ctype = "text/html; charset=utf-8"
                elif cand.endswith(".webp"):
                    ctype = "image/webp"
                elif not ctype:
                    ctype = "application/octet-stream"
                with open(cand, "rb") as f:
                    data = f.read()
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Cache-Control", "no-store" if cand.endswith(".html") else "public, max-age=3600")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return

            self._serve_static(path)

        def do_POST(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            try:
                if path.startswith("/api/execution") and not 0 < int(self.headers.get("Content-Length", 0)) <= 131072:
                    self._send_json(413, {"error": "Execution requests require a body of at most 128 KiB"})
                    return
                body = self._read_json_body()
            except Exception as e:
                if "too large" in str(e):
                    self._send_json(413, {"ok": False, "error": "Request body too large"})
                else:
                    self._send_json(400, {"ok": False, "error": f"Invalid JSON: {e}"})
                return

            if path in {"/api/execution", "/api/execution/control", "/api/execution/tasks"}:
                if not isinstance(body, dict):
                    self._send_json(400, {"error": "Expected a JSON object"})
                    return
                self._execution_request(path, body)
                return

            if path == "/api/settings":
                current = backend.settings.to_dict()
                current.update({k: v for k, v in body.items()
                                if k not in SECRET_FIELDS or v != SAVED_KEY})
                updated = PcSettings.from_dict(current)
                try:
                    backend.save_settings(updated)
                except OSError:
                    self._send_json(500, {"ok": False, "error": "Could not save settings to disk."})
                    return
                self._send_json(200, {"ok": True, "settings": public_settings(backend.settings)})
                return

            if path == "/api/models/live":
                key = str(body.get("apiKey", backend.settings.api_key)).strip()
                if key == SAVED_KEY:
                    key = backend.settings.api_key
                if not key:
                    self._send_json(400, {"ok": False, "error": "Enter Gemini API Key first."})
                    return
                try:
                    models = fetch_live_models(key)
                    backend.discovered_models = models
                    self._send_json(200, {"ok": True, "models": models})
                except Exception as e:
                    self._send_json(502, {"ok": False, "error": str(e)})
                return

            if path == "/api/models/inception":
                key = str(body.get("apiKey", backend.settings.inception_api_key)).strip()
                if key == SAVED_KEY:
                    key = backend.settings.inception_api_key
                if not key:
                    self._send_json(400, {"ok": False, "error": "Enter Inception API Key first."})
                    return
                try:
                    models = fetch_inception_models(key)
                    backend.discovered_inception_models = models
                    self._send_json(200, {"ok": True, "models": models})
                except Exception as e:
                    self._send_json(502, {"ok": False, "error": str(e)})
                return

            if path == "/api/models/openrouter":
                key = str(body.get("apiKey", backend.settings.openrouter_api_key)).strip()
                if key == SAVED_KEY:
                    key = backend.settings.openrouter_api_key
                try:
                    import urllib.request as _ureq
                    headers = {"Accept": "application/json"}
                    if key:
                        headers["Authorization"] = f"Bearer {key}"
                    req = _ureq.Request("https://openrouter.ai/api/v1/models", headers=headers, method="GET")
                    with _ureq.urlopen(req, timeout=15) as resp:
                        raw = json.loads(resp.read().decode("utf-8"))
                    ids = [str(m.get("id", "")).strip() for m in (raw.get("data") or []) if isinstance(m, dict) and m.get("id")]
                    priority = [
                        "openai/gpt-5-mini", "openai/gpt-5", "openai/gpt-5-codex",
                        "anthropic/claude-sonnet-4.5", "deepseek/deepseek-chat-v3-0324:free",
                        "qwen/qwen3-coder:free", "google/gemini-2.5-flash",
                    ]
                    free_ids = [i for i in ids if i.endswith(":free")][:25]
                    ordered = list(dict.fromkeys([m for m in priority if m in ids] + free_ids + ids[:60]))
                    if ordered:
                        backend.discovered_openrouter_models = ordered
                    self._send_json(200, {"ok": True, "models": backend.discovered_openrouter_models})
                except Exception as e:
                    self._send_json(502, {"ok": False, "error": str(e)})
                return

            if path == "/api/providers/test":
                # Settings → Model & API "Test connection": one real tiny
                # request to the chosen text provider (draft key/model/
                # base URL allowed, masked key = saved key). Result is
                # the provider's own pass/fail + reason; keys never echo.
                if not isinstance(body, dict):
                    self._send_json(400, {"ok": False, "error": "Expected a JSON object"})
                    return
                res = backend.test_text_provider(body)
                self._send_json(200, res)
                return

            if path == "/api/session/start":
                res = backend.start_session(body.get("clientId"))
                self._send_json(200 if res.get("ok") else 400, res)
                return

            if path == "/api/tasks/cancel":
                task_id = body.get("id") if isinstance(body, dict) else None
                res = backend.cancel_queued_task(task_id) if type(task_id) is int else {"ok": False, "error": "Invalid task ID."}
                self._send_json(200 if res["ok"] else 409, res)
                return
            if path == "/api/session/stop":
                self._send_json(200, backend.stop_session())
                return

            if path == "/api/session/mute":
                self._send_json(200, backend.toggle_mute())
                return

            if path == "/api/wake_armed":
                if not isinstance(body, dict) or not isinstance(body.get("armed"), bool):
                    self._send_json(400, {"ok": False, "error": "armed (true/false) is required"})
                    return
                self._send_json(200, backend.set_wake_armed(body["armed"]))
                return

            if path == "/api/audio/test":
                if backend.state not in ("idle", "error"):
                    self._send_json(
                        200,
                        {
                            "ok": True,
                            "activeInput": backend.audio_engine.active_input_label,
                            "micAmp": backend.mic_amp,
                            "note": "Session is currently active.",
                        },
                    )
                    return
                inp = str(body.get("inputDevice", backend.settings.input_device) or "auto")
                outp = str(body.get("outputDevice", backend.settings.output_device) or "auto")
                peaks: List[float] = []
                probe = PcAudioEngine(
                    on_mic_chunk=lambda _b: None,
                    on_amplitude=lambda m, _s: peaks.append(float(m)),
                )
                try:
                    probe.start(input_device=inp, output_device=outp)
                    time.sleep(0.5)
                    label = probe.active_input_label
                    sr = probe._in_samplerate
                except Exception as e:
                    self._send_json(400, {"ok": False, "error": str(e)})
                    return
                finally:
                    probe.stop()
                peak = max(peaks) if peaks else 0.0
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "activeInput": label,
                        "sampleRate": sr,
                        "peakLevel": round(peak, 3),
                    },
                )
                return

            if path == "/api/chat":
                res = backend.send_text(str(body.get("text", "")))
                self._send_json(200 if res.get("ok") else 400, res)
                return

            if path == "/api/sessions/new":
                # Dashboard "+ New Chat": fresh conversation, old one
                # stays in the sidebar list (nothing deleted).
                label = str(body.get("label") or "").strip() or None
                res = backend.new_text_session(label)
                if res.get("ok"):
                    backend._broadcast({"type": "sessions_changed"})
                self._send_json(200 if res.get("ok") else 400, res)
                return

            if path == "/api/sessions/switch":
                # Dashboard sidebar: open a saved conversation.
                res = backend.switch_text_session(
                    str(body.get("sessionId") or "").strip()
                )
                if res.get("ok"):
                    backend._broadcast({"type": "sessions_changed"})
                self._send_json(200 if res.get("ok") else 404, res)
                return

            if path == "/api/multi-agent/run":
                raw_obj = str(body.get("objective") or body.get("rawRequest") or "").strip()
                if not raw_obj:
                    self._send_json(400, {"ok": False, "error": "objective is required."})
                    return
                from src.intelligence.multi_agent import enhance_voice_prompt

                should_enhance = bool(body.get("enhance", True))
                working_dir = str(body.get("workingDir") or "").strip()
                if should_enhance:
                    pkg = enhance_voice_prompt(raw_obj, working_dir=working_dir)
                    prompt_to_run = pkg["enhancedPrompt"]
                else:
                    pkg = {}
                    prompt_to_run = raw_obj
                contenders = body.get("contenders") if isinstance(body.get("contenders"), list) else None
                rec = backend.multi_agent.run(
                    prompt_to_run,
                    mode=str(body.get("mode") or backend.multi_agent.config.execution_mode),
                    voice_enhanced=pkg,
                    background=bool(body.get("background", True)),
                    contenders=contenders,
                )
                self._send_json(200, {"ok": True, "run": rec})
                return

            if path == "/api/mcp/servers":
                try:
                    connect_now = bool(body.get("connect", True))
                    res = backend.mcp_manager.upsert_server(body, connect=connect_now)
                    self._send_json(200, {"ok": True, **res})
                except Exception as exc:
                    self._send_json(400, {"ok": False, "error": str(exc)})
                return

            if path == "/api/mcp/servers/toggle":
                sid = str(body.get("id") or "").strip()
                action = str(body.get("action") or "connect").strip().lower()
                if not sid:
                    self._send_json(400, {"ok": False, "error": "id is required."})
                    return
                if action in ("disconnect", "stop", "off"):
                    res = backend.mcp_manager.disconnect_server(sid)
                else:
                    res = backend.mcp_manager.connect_server(sid)
                self._send_json(200 if res.get("ok") else 400, res)
                return

            if path == "/api/desktop-hud/toggle":
                action = str(body.get("action") or "toggle").strip().lower()
                if action == "show":
                    res = backend.desktop_hud.show()
                elif action in ("hide", "close"):
                    res = backend.desktop_hud.close()
                else:
                    res = backend.desktop_hud.toggle()
                self._send_json(200 if res.get("ok") else 400, res)
                return

            if path == "/api/desktop-hud/voice-toggle":
                res = backend.toggle_voice_from_hud()
                self._send_json(200 if res.get("ok") else 400, res)
                return

            if path == "/api/memory-files":
                res = backend.consolidator.write_files(
                    soul=body.get("soul") if "soul" in body else None,
                    identity=body.get("identity") if "identity" in body else None,
                    memory=body.get("memory") if "memory" in body else None,
                )
                backend._broadcast({"type": "memory_files_changed", "memoryFiles": res})
                self._send_json(200 if res.get("ok") else 400, res)
                return

            if path == "/api/memory-files/consolidate":
                res = backend.consolidator.consolidate(
                    reason=str(body.get("reason") or "manual_compress"),
                    force=bool(body.get("force", True)),
                )
                snapshot = backend.consolidator.read_files()
                backend._broadcast({"type": "memory_files_changed", "memoryFiles": snapshot})
                self._send_json(200 if res.get("ok") else 400, {**res, "memoryFiles": snapshot})
                return

            if path == "/api/skills/refresh":
                backend.intelligence.skills.refresh()
                skills_data = backend.intelligence.list_skills()
                backend._broadcast({"type": "skills_changed", "skills": skills_data})
                self._send_json(200, skills_data)
                return

            if path == "/api/macros/start":
                res = backend.macro_recorder.start_recording(
                    name=str(body.get("name") or ""),
                    description=str(body.get("description") or ""),
                )
                self._send_json(200 if res.get("ok") else 400, res)
                return

            if path == "/api/macros/stop":
                res = backend.macro_recorder.stop_recording(save=bool(body.get("save", True)))
                self._send_json(200 if res.get("ok") else 400, res)
                return

            if path == "/api/macros/replay":
                mid = str(body.get("id") or "").strip()
                res = backend.macro_recorder.replay_macro(mid)
                self._send_json(200 if res.get("ok") else 400, res)
                return

            if path == "/api/macros/to-cron":
                mid = str(body.get("id") or "").strip()
                res = backend.macro_recorder.promote_to_cron(
                    mid,
                    backend.memory_store,
                    schedule_type=str(body.get("scheduleType") or "daily"),
                    schedule_value=str(body.get("scheduleValue") or "09:00"),
                    title=body.get("title"),
                )
                if res.get("ok"):
                    backend._broadcast({"type": "data_changed"})
                self._send_json(200 if res.get("ok") else 400, res)
                return

            if path == "/api/rag/roots":
                roots = body.get("roots") if isinstance(body.get("roots"), list) else []
                st = backend.rag_index.set_roots(roots)
                self._send_json(200, st)
                return

            if path == "/api/rag/index":
                roots = body.get("roots") if isinstance(body.get("roots"), list) else None
                res = backend.rag_index.index_roots(roots=roots, force=bool(body.get("force", False)))
                self._send_json(200, {**res, "status": backend.rag_index.status()})
                return

            if path == "/api/telegram/test":
                res = backend.telegram_bridge.test_connection()
                self._send_json(200 if res.get("ok") else 400, res)
                return

            if path == "/api/telegram/detect-chat":
                res = backend.telegram_bridge.detect_recent_chat_id()
                self._send_json(200 if res.get("ok") else 400, res)
                return

            if path == "/api/multi-agent/cancel":
                rid = str(body.get("runId") or "").strip()
                ok = backend.multi_agent.cancel_run(rid)
                self._send_json(200 if ok else 404, {"ok": ok})
                return

            if path == "/api/multi-agent/resume":
                rid = str(body.get("runId") or "").strip()
                try:
                    rec = backend.multi_agent.resume_run(rid)
                    self._send_json(200, {"ok": True, "run": rec})
                except Exception as exc:
                    self._send_json(400, {"ok": False, "error": str(exc)})
                return

            if path == "/api/multi-agent/config":
                cfg = backend.multi_agent.update_config(body if isinstance(body, dict) else {})
                backend._broadcast({"type": "multi_agent_config", "config": cfg})
                self._send_json(200, {"ok": True, "config": cfg})
                return

            if path == "/api/memories":
                content = str(body.get("content", "")).strip()
                category = str(body.get("category", "note")).strip() or "note"
                importance = int(body.get("importance", 4) or 4)
                res = backend.memory_store.save_memory(content, category=category, importance=importance)
                if res.get("ok"):
                    backend._broadcast({"type": "data_changed"})
                self._send_json(200 if res.get("ok") else 400, res)
                return

            if path == "/api/cron":
                title = str(body.get("title", "")).strip() or "Reminder"
                instruction = str(body.get("instruction", "")).strip() or title
                stype = str(body.get("scheduleType", "once")).strip() or "once"
                sval = str(body.get("scheduleValue", "10m")).strip() or "10m"
                auto_exec = bool(body.get("autoExecute", False))
                action_type = str(body.get("actionType", "agent") or "agent")
                action_target = str(body.get("actionTarget", "") or "")
                active_hours = str(body.get("activeHours") or "").strip() or None
                timezone = str(body.get("timezone") or "").strip() or None
                stagger_ms = body.get("staggerMs")
                max_runs = body.get("maxRuns")
                try:
                    res = backend.memory_store.create_cron_job(
                        title=title,
                        instruction=instruction,
                        schedule_type=stype,
                        schedule_value=sval,
                        auto_execute=auto_exec,
                        action_type=action_type,
                        action_target=action_target,
                        active_hours=active_hours,
                        timezone=timezone,
                        stagger_ms=stagger_ms,
                        max_runs=max_runs,
                    )
                    backend._broadcast({"type": "data_changed"})
                    self._send_json(200, res)
                except Exception as e:
                    self._send_json(400, {"ok": False, "error": str(e)})
                return

            if path == "/api/cron/toggle":
                job_id = body.get("id") if isinstance(body, dict) else None
                enabled = body.get("enabled") if isinstance(body, dict) else None
                if type(job_id) is not int or not isinstance(enabled, bool):
                    self._send_json(400, {"ok": False, "error": "Invalid job ID or enabled flag."})
                    return
                ok = backend.memory_store.toggle_cron_job(job_id, enabled)
                if ok:
                    backend._broadcast({"type": "data_changed"})
                self._send_json(200 if ok else 404, {"ok": ok})
                return

            # Run 91 — queued manual run (OpenClaw enqueueRun): POST
            # /api/cron/<id>/run only admits the run and returns its
            # runId at once — the fire happens on the scheduler's
            # worker thread, so a long macro no longer blocks this
            # HTTP handler (Run 89 limitation (57)). The dashboard
            # follows the run with GET /api/cron/runs/<runId>. A
            # refused run (disabled, queue-full) is still a 200,
            # only a missing job is a 404. The data_changed broadcast
            # now comes from the scheduler's on_manual_run_finished
            # callback, when the run actually fired. Run 93: a repeat
            # run of a firing job is admitted and queues behind it,
            # so already-running is no longer an admission refusal.
            if path.startswith("/api/cron/") and path.endswith("/run"):
                try:
                    jid = int(path[: -len("/run")].rsplit("/", 1)[-1])
                except ValueError:
                    self._send_json(400, {"ok": False, "error": "Invalid job ID"})
                    return
                res = backend.cron_scheduler.enqueue_job_run(jid)
                if res.get("reason") == "not_found":
                    self._send_json(404, res)
                    return
                self._send_json(200, res)
                return

            if path == "/api/screenshot":
                b64 = backend.controller.capture_screenshot_base64()
                if not b64:
                    self._send_json(500, {"ok": False, "error": "Screenshot capture failed"})
                else:
                    self._send_json(200, {"ok": True, "imageBase64": b64})
                return

            if path == "/api/browser/launch-chrome":
                prof = backend.browser_provider._effective_profile()
                res = backend.browser_provider.launch_real_chrome_cdp(9222, profile=prof)
                if res.get("ok"):
                    backend._append_log(
                        "System",
                        f"Real Chrome launched with CDP port 9222 (profile={res.get('profile', prof)}).",
                        kind="system",
                    )
                    backend._broadcast_state()
                self._send_json(200 if res.get("ok") else 500, res)
                return

            if path == "/api/browser/profile":
                target = str(body.get("profile", "") or "").strip()
                res = backend.browser_provider.switch_profile(
                    profile_query=target,
                    persist_callback=backend.set_chrome_profile,
                    reopen_url=str(body.get("reopenUrl", "") or ""),
                    open_in_real_chrome=bool(body.get("openInRealChrome", False)),
                )
                self._send_json(200 if res.get("ok") else 400, res)
                return

            if path == "/api/browser/sync-chrome":
                prof = str(body.get("profile", "") or "").strip() or None
                res = backend.browser_provider.launch_real_chrome_sync_page(profile=prof)
                if res.get("ok"):
                    backend._append_log(
                        "System",
                        f"Opened chrome://inspect/#remote-debugging in real Chrome ({res.get('profile')}). Enable the toggle so Rose attaches to your signed-in tabs.",
                        kind="system",
                    )
                self._send_json(200 if res.get("ok") else 500, res)
                return

            if path == "/api/agents/call":
                res = backend.controller.execute("call_pc_agent", body if isinstance(body, dict) else {})
                self._send_json(200 if res.get("ok") else 400, res)
                return

            if path == "/api/intelligence/controls":
                res = backend.intelligence.update_controls(body if isinstance(body, dict) else {})
                self._send_json(200, {"ok": True, "controls": res})
                return

            if path == "/api/intelligence/goals":
                res = backend.controller.execute("manage_goal", body if isinstance(body, dict) else {})
                if res.get("ok"):
                    backend._broadcast({"type": "intelligence_changed"})
                self._send_json(200 if res.get("ok") else 400, res)
                return

            if path == "/api/intelligence/user-model/correct":
                res = backend.controller.execute("correct_user_model", body if isinstance(body, dict) else {})
                if res.get("ok"):
                    backend._broadcast({"type": "intelligence_changed"})
                self._send_json(200 if res.get("ok") else 400, res)
                return

            if path == "/api/intelligence/recommendations/feedback":
                res = backend.intelligence.recommendations.record_feedback(
                    rec_id=int(body.get("id", 0) or 0),
                    accepted=bool(body.get("accepted", True)),
                    note=str(body.get("note", "") or ""),
                )
                if res.get("ok"):
                    backend._broadcast({"type": "intelligence_changed"})
                self._send_json(200 if res.get("ok") else 400, res)
                return

            if path == "/api/intelligence/causal":
                res = backend.intelligence.uncertainty.propose_causal_hypothesis(
                    phenomenon=str(body.get("phenomenon", "") or ""),
                    proposed_cause=str(body.get("proposedCause", "") or ""),
                    counterfactual=str(body.get("counterfactual", "") or ""),
                    competing_causes=body.get("competingCauses") if isinstance(body.get("competingCauses"), list) else None,
                    supporting_evidence=body.get("supportingEvidence") if isinstance(body.get("supportingEvidence"), list) else None,
                    contradicting_evidence=body.get("contradictingEvidence") if isinstance(body.get("contradictingEvidence"), list) else None,
                )
                if res.get("ok"):
                    backend._broadcast({"type": "intelligence_changed"})
                self._send_json(200 if res.get("ok") else 400, res)
                return

            if path == "/api/intelligence/rollback":
                batch_id = str(body.get("batchId", "") or "").strip()
                res = backend.intelligence.rollback_batch(batch_id)
                self._send_json(200 if res.get("ok") else 404, res)
                return

            if path == "/api/intelligence/recalibrate":
                res = backend.intelligence.uncertainty.recalibrate_model_version()
                backend._broadcast({"type": "intelligence_changed"})
                self._send_json(200, res)
                return

            if path == "/api/intelligence/plan_goal":
                res = backend.start_goal_plan(str((body if isinstance(body, dict) else {}).get("goal", "") or ""))
                self._send_json(200 if res.get("ok") else 400, res)
                return

            if path == "/api/intelligence/plan_goal/decision":
                # Run 27: the dashboard's approve/decline for an organise
                # plan's pending file moves. Unknown id -> 404 like the
                # GET route; a non-bool `approved` or a plan in the wrong
                # state -> 400.
                body_dict = body if isinstance(body, dict) else {}
                res = backend.decide_goal_plan(str(body_dict.get("id", "") or ""), body_dict.get("approved"))
                if res.get("ok"):
                    status = 200
                elif "unknown goal plan id" in str(res.get("error", "")):
                    status = 404
                else:
                    status = 400
                self._send_json(status, res)
                return

            if path == "/api/workspace/open":
                root_dir = backend.workspace_info.get("root") or get_workspace_paths()["root"]
                try:
                    if os.name == "nt":
                        os.startfile(root_dir)
                    self._send_json(200, {"ok": True, "root": root_dir})
                except Exception as e:
                    self._send_json(500, {"ok": False, "error": str(e)})
                return

            if path == "/api/projects/record":
                res = backend.intelligence.projects.record_session_activity(
                    agent_id=str(body.get("agent", "") or "antigravity"),
                    project=str(body.get("project", "") or ""),
                    working_dir=str(body.get("workingDir", "") or ""),
                    session_id=str(body.get("sessionId", "") or ""),
                    session_title=str(body.get("sessionTitle", "") or ""),
                    mode=str(body.get("mode", "interactive") or "interactive"),
                    action=str(body.get("action", "manual_save") or "manual_save"),
                    prompt=str(body.get("prompt", "") or ""),
                    summary=str(body.get("summary", "") or ""),
                )
                if res.get("ok"):
                    backend._broadcast({"type": "intelligence_changed"})
                self._send_json(200 if res.get("ok") else 400, res)
                return

            if path == "/api/projects/resume":
                res = backend.controller.execute("resume_project_session", body if isinstance(body, dict) else {})
                if res.get("ok"):
                    backend._broadcast({"type": "intelligence_changed"})
                self._send_json(200 if res.get("ok") else 400, res)
                return

            if path == "/api/vault":
                res = backend.vault.save_entry(
                    label=str(body.get("label", "") or ""),
                    site_url=str(body.get("siteUrl", "") or ""),
                    username=str(body.get("username", "") or ""),
                    email=str(body.get("email", "") or ""),
                    password=str(body.get("password", "") or ""),
                    notes=str(body.get("notes", "") or ""),
                    entry_id=int(body["id"]) if body.get("id") else None,
                )
                if res.get("ok"):
                    backend._broadcast({"type": "vault_changed"})
                self._send_json(200 if res.get("ok") else 400, res)
                return

            if path == "/api/vault/autofill":
                res = backend.vault.blind_autofill(
                    site_or_url=str(body.get("siteOrUrl", "") or ""),
                    entry_id=int(body["id"]) if body.get("id") else None,
                    field=str(body.get("field", "both") or "both"),
                    method=str(body.get("method", "copy_paste") or "copy_paste"),
                    browser_provider=backend.browser_provider,
                    auto_submit=bool(body.get("autoSubmit", False)),
                )
                if res.get("ok"):
                    backend._broadcast({"type": "vault_changed"})
                self._send_json(200 if res.get("ok") else 400, res)
                return

            if path == "/api/vault/reveal":
                res = backend.vault.reveal_for_local_ui(int(body.get("id", 0) or 0))
                self._send_json(200 if res.get("ok") else 404, res)
                return

            if path == "/api/vault/save-prompt":
                # Extension-detected sign-in. Credentials go into the
                # in-memory pending prompt only — never logged, never
                # broadcast, never saved without dashboard approval.
                res = backend.vault_prompts.submit(
                    site_url=str(body.get("siteUrl", "") or body.get("url", "") or ""),
                    username=str(body.get("username", "") or ""),
                    password=str(body.get("password", "") or ""),
                )
                self._send_json(200, res)
                return

            if path == "/api/vault/save-prompt/accept":
                res = backend.vault_prompts.accept(str(body.get("promptId", "") or ""))
                self._send_json(200 if res.get("ok") else 404, res)
                return

            if path == "/api/vault/save-prompt/dismiss":
                res = backend.vault_prompts.dismiss(
                    str(body.get("promptId", "") or ""),
                    never=bool(body.get("never", False)),
                )
                self._send_json(200 if res.get("ok") else 404, res)
                return

            if path == "/api/agent-link/token":
                # Generate/regenerate the pairing token. Returned ONCE
                # for the dashboard to show + copy; afterwards only the
                # masked settings value exists. Old token dies now.
                try:
                    res = backend.regenerate_agent_link_token()
                except OSError:
                    self._send_json(500, {"ok": False, "error": "Could not save the token to disk."})
                    return
                self._send_json(200, res)
                return

            if path == "/api/extension/release":
                res = backend.extension_bridge.release_tabs()
                self._send_json(200 if res.get("ok") else 400, res)
                return

            self._send_json(404, {"ok": False, "error": "Not found"})

        def do_PUT(self) -> None:
            # Run 88 — the only PUT route: update a cron job (OpenClaw
            # cron.update). A partial patch: only the fields present in
            # the body change; an explicit null clears activeHours /
            # timezone / staggerMs. Validation lives in the store and
            # raises ValueError on a bad patch (400); a missing job is
            # a 404. Mirrors the POST /api/cron field names.
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            try:
                body = self._read_json_body()
            except Exception as e:
                if "too large" in str(e):
                    self._send_json(413, {"ok": False, "error": "Request body too large"})
                else:
                    self._send_json(400, {"ok": False, "error": f"Invalid JSON: {e}"})
                return
            if path.startswith("/api/cron/"):
                try:
                    jid = int(path.rsplit("/", 1)[-1])
                except ValueError:
                    self._send_json(400, {"ok": False, "error": "Invalid job ID"})
                    return
                if not isinstance(body, dict):
                    self._send_json(400, {"ok": False, "error": "Expected a JSON object"})
                    return
                api_to_store = {
                    "title": "title",
                    "instruction": "instruction",
                    "scheduleType": "schedule_type",
                    "scheduleValue": "schedule_value",
                    "autoExecute": "auto_execute",
                    "actionType": "action_type",
                    "actionTarget": "action_target",
                    "activeHours": "active_hours",
                    "timezone": "timezone",
                    "staggerMs": "stagger_ms",
                    "maxRuns": "max_runs",
                    "enabled": "enabled",
                }
                unknown = sorted(set(body) - set(api_to_store))
                if unknown:
                    self._send_json(
                        400,
                        {"ok": False, "error": f"Unknown field(s): {', '.join(unknown)}"},
                    )
                    return
                patch = {
                    api_to_store[k]: v for k, v in body.items()
                }
                try:
                    res = backend.memory_store.update_cron_job(jid, **patch)
                except (ValueError, TypeError) as e:
                    self._send_json(400, {"ok": False, "error": str(e)})
                    return
                if res is None:
                    self._send_json(404, {"ok": False, "error": "Job not found"})
                    return
                backend._broadcast({"type": "data_changed"})
                self._send_json(200, res)
                return
            self._send_json(404, {"ok": False, "error": "Not found"})

        def do_DELETE(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            if path == "/api/tasks/history":
                with backend._lock:
                    backend.memory_store.clear_finished_tasks()
                    backend._publish_tasks()
                self._send_json(200, {"ok": True})
                return
            if path == "/api/commands":
                backend.clear_commands()
                self._send_json(200, {"ok": True})
                return
            if path.startswith("/api/sessions/"):
                # Dashboard sidebar trash icon: delete one conversation
                # (session file + its dashboard chat lines).
                sid = urllib.parse.unquote(path.rsplit("/", 1)[-1]).strip()
                if not sid:
                    self._send_json(400, {"ok": False, "error": "session id is required."})
                    return
                res = backend.delete_text_session(sid)
                self._send_json(200 if res.get("ok") else 404, res)
                return
            if path == "/api/macros" or path.startswith("/api/macros/"):
                qs = urllib.parse.parse_qs(parsed.query)
                mid = (qs.get("id") or [""])[0].strip()
                if not mid and path.startswith("/api/macros/"):
                    mid = path.rsplit("/", 1)[-1].strip()
                res = backend.macro_recorder.delete_macro(mid)
                self._send_json(200 if res.get("ok") else 404, res)
                return
            if path == "/api/mcp/servers" or path.startswith("/api/mcp/servers/"):
                qs = urllib.parse.parse_qs(parsed.query)
                sid = (qs.get("id") or [""])[0].strip()
                if not sid and path.startswith("/api/mcp/servers/"):
                    sid = path.rsplit("/", 1)[-1].strip()
                if not sid:
                    self._send_json(400, {"ok": False, "error": "id is required."})
                    return
                res = backend.mcp_manager.delete_server(sid)
                self._send_json(200 if res.get("ok") else 404, res)
                return

            if path.startswith("/api/memories/"):
                try:
                    mid = int(path.rsplit("/", 1)[-1])
                except ValueError:
                    self._send_json(400, {"ok": False, "error": "Invalid memory ID"})
                    return
                ok = backend.memory_store.delete_memory(mid)
                if ok:
                    backend._broadcast({"type": "data_changed"})
                self._send_json(200, {"ok": ok})
                return

            if path.startswith("/api/intelligence/goal/"):
                try:
                    gid = int(path.rsplit("/", 1)[-1])
                except ValueError:
                    self._send_json(400, {"ok": False, "error": "Invalid goal ID"})
                    return
                ok = backend.intelligence.goals.delete_goal(gid)
                if ok:
                    backend._broadcast({"type": "intelligence_changed"})
                self._send_json(200, {"ok": ok})
                return

            if path.startswith("/api/intelligence/user-model/"):
                try:
                    uid = int(path.rsplit("/", 1)[-1])
                except ValueError:
                    self._send_json(400, {"ok": False, "error": "Invalid user model entry ID"})
                    return
                ok = backend.intelligence.user_model.delete_entry(uid)
                if ok:
                    backend._broadcast({"type": "intelligence_changed"})
                self._send_json(200, {"ok": ok})
                return

            if path.startswith("/api/intelligence/relationship/"):
                try:
                    rid = int(path.rsplit("/", 1)[-1])
                except ValueError:
                    self._send_json(400, {"ok": False, "error": "Invalid relationship ID"})
                    return
                ok = backend.intelligence.kg.delete_relationship(rid)
                if ok:
                    backend._broadcast({"type": "intelligence_changed"})
                self._send_json(200, {"ok": ok})
                return

            if path.startswith("/api/projects/"):
                try:
                    pid = int(path.rsplit("/", 1)[-1])
                except ValueError:
                    self._send_json(400, {"ok": False, "error": "Invalid project ID"})
                    return
                ok = backend.intelligence.projects.delete_project(pid)
                if ok:
                    backend._broadcast({"type": "intelligence_changed"})
                self._send_json(200, {"ok": ok})
                return

            if path.startswith("/api/vault/never/"):
                domain = urllib.parse.unquote(path[len("/api/vault/never/"):]).strip()
                if not domain:
                    self._send_json(400, {"ok": False, "error": "Domain is required."})
                    return
                never_sites = backend.vault.remove_never_site(domain)
                backend._broadcast({"type": "vault_changed"})
                self._send_json(200, {"ok": True, "neverSites": never_sites})
                return

            if path.startswith("/api/vault/"):
                try:
                    vid = int(path.rsplit("/", 1)[-1])
                except ValueError:
                    self._send_json(400, {"ok": False, "error": "Invalid vault entry ID"})
                    return
                ok = backend.vault.delete_entry(vid)
                if ok:
                    backend._broadcast({"type": "vault_changed"})
                self._send_json(200, {"ok": ok})
                return

            if path.startswith("/api/cron/"):
                try:
                    jid = int(path.rsplit("/", 1)[-1])
                except ValueError:
                    self._send_json(400, {"ok": False, "error": "Invalid job ID"})
                    return
                ok = backend.memory_store.delete_cron_job(jid)
                if ok:
                    backend._broadcast({"type": "data_changed"})
                self._send_json(200, {"ok": ok})
                return

            self._send_json(404, {"ok": False, "error": "Not found"})

        def _serve_static(self, req_path: str) -> None:
            if not os.path.isdir(WEB_DIST_DIR):
                msg = (
                    b"<h1>Rose Web UI not built yet</h1>"
                    b"<p>Run <code>npm install && npm run build</code> inside <code>pc_agent/web</code>.</p>"
                )
                self.send_response(503)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(msg)))
                self.end_headers()
                self.wfile.write(msg)
                return

            rel = urllib.parse.unquote(req_path.lstrip("/")) or "index.html"
            candidate = os.path.abspath(os.path.join(WEB_DIST_DIR, rel))
            dist_abs = os.path.abspath(WEB_DIST_DIR)
            # Segment-aware containment: a plain startswith(dist_abs) also
            # admits siblings like web/dist_evil/ when rel contains "..".
            try:
                inside_dist = os.path.commonpath([candidate, dist_abs]) == dist_abs
            except ValueError:
                inside_dist = False
            if not inside_dist or not os.path.isfile(candidate):
                candidate = os.path.join(dist_abs, "index.html")

            ctype, _ = mimetypes.guess_type(candidate)
            if candidate.endswith(".js") or candidate.endswith(".mjs"):
                ctype = "application/javascript; charset=utf-8"
            elif candidate.endswith(".css"):
                ctype = "text/css; charset=utf-8"
            elif not ctype:
                ctype = "application/octet-stream"

            with open(candidate, "rb") as f:
                data = f.read()
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            if candidate.endswith(".html"):
                self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
                self.send_header("Pragma", "no-cache")
                self.send_header("Expires", "0")
            elif rel.startswith("assets/"):
                self.send_header("Cache-Control", "public, max-age=31536000, immutable")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    return RoseHttpHandler


async def _run_ws_server(backend: RosePcBackend) -> None:
    backend._ws_loop = asyncio.get_running_loop()

    async def handler(ws):
        origin_hdr = ""
        try:
            origin_hdr = str((getattr(getattr(ws, "request", None), "headers", None) or {}).get("Origin") or "")
        except Exception:
            origin_hdr = ""
        is_extension = origin_hdr.startswith("chrome-extension://")
        # The floating HUD (widget + HUD page) shares this server but
        # has no mic: it connects with ?client=hud so it is never
        # picked as audio owner and its reconnects never stop voice.
        req_path = str(getattr(getattr(ws, "request", None), "path", "") or "")
        client_role = client_role_from_path(req_path)
        if not is_extension:
            with backend._lock:
                backend._ws_clients.add(ws)
                backend._ws_client_roles[ws] = client_role
            if client_role == "dashboard":
                backend._adopt_audio_owner_if_needed(ws)
        try:
            if not is_extension:
                # get_snapshot() does DB queries, profile/audio-device
                # enumeration and socket probes — far too heavy to run inline
                # on the event-loop thread, where it would stall audio and
                # telemetry for every connected client.
                snapshot = await asyncio.to_thread(backend.get_snapshot)
                await ws.send(json.dumps({"type": "snapshot", "clientId": str(ws.id), "snapshot": snapshot}))
            async for raw in ws:
                if isinstance(raw, (bytes, bytearray)):
                    if is_extension:
                        continue
                    if backend._browser_audio_allowed(ws):
                        backend._note_mic_frame(bytes(raw), sent=True)
                        backend.live_client.send_audio_threadsafe(bytes(raw))
                    elif backend.state not in ("idle", "error"):
                        # Live session but this tab's PCM was refused
                        # (not owner / muted / PC mic owns input).
                        backend._note_mic_frame(bytes(raw), sent=False)
                    elif (
                        backend.state in ("idle", "error")
                        and backend.settings.wake_word_enabled
                        and not backend.muted
                        and not backend._pc_wake_active()
                    ):
                        # Browser-mic wake listening — skipped while the
                        # PC mic owns wake listening (Run 16): two
                        # interleaved wake inputs would score garbage.
                        trig = await asyncio.to_thread(backend.wake_detector.feed_pcm16k, bytes(raw))
                        if trig:
                            backend._on_wake_trigger(trig, str(ws.id))
                    continue
                try:
                    msg = json.loads(raw)
                except Exception:
                    continue
                if isinstance(msg, dict) and str(msg.get("type") or "").startswith("extension_"):
                    if msg.get("type") == "extension_hello":
                        is_extension = True
                        with backend._lock:
                            backend._ws_clients.discard(ws)
                            backend._ws_client_roles.pop(ws, None)
                        backend.extension_bridge.attach(ws, backend._ws_loop, msg)
                        await ws.send(json.dumps({"type": "extension_ack", "ok": True}))
                    else:
                        backend.extension_bridge.handle_message(msg)
                    continue
                if is_extension:
                    continue
                action = msg.get("action")
                if action == "start_session":
                    backend.start_session(str(ws.id))
                elif action == "stop_session":
                    backend.stop_session()
                elif action == "toggle_mute":
                    backend.toggle_mute()
                elif action == "send_text":
                    backend.send_text(str(msg.get("text", "")))
        except Exception:
            pass
        finally:
            if is_extension:
                backend.extension_bridge.detach(ws)
            else:
                with backend._lock:
                    backend._ws_clients.discard(ws)
                    backend._ws_client_roles.pop(ws, None)
                    if backend._audio_owner is ws:
                        if backend._local_mic_active():
                            # PC mic feeds the session — the tab was
                            # only watching. Keep voice alive headless;
                            # the next dashboard tab adopts ownership.
                            backend._audio_owner = None
                            backend._broadcast_state()
                        else:
                            # Browser mic was the input; its tab is
                            # gone, so the session has no ears left.
                            backend.stop_session()

    ws_origins = [
        *dashboard_origins(backend.http_port),
        re.compile(r"^chrome-extension://[a-p]{32}$"),
    ]
    async with websockets.serve(handler, "127.0.0.1", backend.ws_port, origins=ws_origins):
        while backend._running:
            await asyncio.sleep(0.5)


def _get_running_instance(port: int) -> Optional[Dict[str, Any]]:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.6):
            pass
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/health", timeout=1.0) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            if isinstance(data, dict) and data.get("ok"):
                return data
    except Exception:
        pass
    return None


def _is_already_running(port: int) -> bool:
    return _get_running_instance(port) is not None


def _stop_running_instance(port: int, info: Dict[str, Any]) -> bool:
    pid = info.get("pid")
    if not isinstance(pid, int) or pid <= 0 or pid == os.getpid():
        return False
    try:
        if sys.platform == "win32":
            # NO /T here: during self-update the replacement process is a
            # CHILD of the old instance, so a tree kill murders the
            # replacement along with the old process (seen live 11 Dec
            # 2026: restart.log showed the spawn, then silence).
            subprocess.run(
                ["taskkill", "/F", "/PID", str(pid)],
                capture_output=True,
                timeout=8,
                check=False,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
        else:
            os.kill(pid, signal.SIGTERM)
    except Exception:
        return False
    deadline = time.time() + 5.0
    while time.time() < deadline:
        if not _is_already_running(port):
            return True
        time.sleep(0.2)
    return not _is_already_running(port)


def _ensure_stdio_streams() -> None:
    """Redirect None stdout/stderr when launched silently via pythonw.exe."""
    if sys.stdout is not None and sys.stderr is not None:
        return
    try:
        logs_dir = get_workspace_paths()["agent_logs_dir"]
        os.makedirs(logs_dir, exist_ok=True)
        log_file = open(os.path.join(logs_dir, "rose_runtime.log"), "a", encoding="utf-8", errors="replace")
        if sys.stdout is None:
            sys.stdout = log_file
        if sys.stderr is None:
            sys.stderr = log_file
    except Exception:
        devnull = open(os.devnull, "w", encoding="utf-8")
        if sys.stdout is None:
            sys.stdout = devnull
        if sys.stderr is None:
            sys.stderr = devnull


def main() -> None:
    _ensure_stdio_streams()
    parser = argparse.ArgumentParser(description="Rose PC Web Agent")
    parser.add_argument("--port", type=int, default=DEFAULT_HTTP_PORT)
    parser.add_argument("--ws-port", type=int, default=DEFAULT_WS_PORT)
    parser.add_argument("--no-browser", action="store_true")
    parser.add_argument("--tray", action="store_true", help="Show Windows system tray icon for silent desktop app mode")
    parser.add_argument("--replace", action="store_true", help="Stop an older running Rose instance on this port before starting")
    args = parser.parse_args()

    url = f"http://127.0.0.1:{args.port}"
    running_info = _get_running_instance(args.port)
    if running_info is not None:
        if args.replace and _stop_running_instance(args.port, running_info):
            running_info = None
        else:
            other_root = str(running_info.get("repoRoot") or "").strip()
            other_pid = running_info.get("pid")
            print(f"Rose PC Web Agent already running at {url}")
            if other_root and os.path.normcase(os.path.abspath(other_root)) != os.path.normcase(os.path.abspath(str(REPO_ROOT))):
                print(f"Running instance path: {other_root} (PID {other_pid or 'unknown'}).")
                print(f"Current folder is {REPO_ROOT}. Pass --replace or quit the old tray instance to use this folder's .env.")
            elif not running_info.get("hasGeminiKey"):
                print("Note: The running instance has no GEMINI_API_KEY loaded; restart it or pass --replace after editing .env.")
            if not args.no_browser:
                webbrowser.open(url)
            return

    backend = RosePcBackend(http_port=args.port, ws_port=args.ws_port)
    backend.start_background_workers()

    ws_thread = threading.Thread(
        target=lambda: asyncio.run(_run_ws_server(backend)),
        daemon=True,
        name="RoseWebSocketThread",
    )
    ws_thread.start()

    httpd = ThreadingHTTPServer(("127.0.0.1", args.port), make_http_handler(backend))
    print(f"Rose PC Web Agent running at {url} (WS: ws://127.0.0.1:{args.ws_port})")

    tray = None
    if args.tray:
        try:
            from src.integrations.tray_icon import RoseTrayIcon

            tray = RoseTrayIcon(
                dashboard_url=url,
                on_toggle_hud=lambda: backend.desktop_hud.toggle(),
                on_toggle_voice=lambda: backend.toggle_voice_from_hud(),
                on_quit=lambda: httpd.shutdown(),
            )
            tray.start()
        except Exception:
            tray = None

    if not args.no_browser:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()

    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        if tray is not None:
            tray.stop()
        backend.stop_all()
        httpd.server_close()


if __name__ == "__main__":
    main()
