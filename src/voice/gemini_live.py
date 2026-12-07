import asyncio
import base64
import json
import logging
import os
import ssl
import threading
import urllib.parse
import urllib.request
from dataclasses import dataclass, asdict
from typing import Any, Callable, Dict, List, Optional

import websockets
from src.core.approval import VALID_LEVELS
from websockets.exceptions import ConnectionClosed

from src.automation.pc_controller import PC_TOOL_DECLARATIONS

logger = logging.getLogger(__name__)

WS_BASE = (
    "wss://generativelanguage.googleapis.com/ws/"
    "google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContent"
)

RECONNECT_DELAYS = (1, 2, 4)


class _FatalLiveError(Exception):
    """A live-session error that must NOT be retried (bad key, policy, bad setup)."""


# Server-sent error payloads: {"error": {"code": 401, "status": "UNAUTHENTICATED", ...}}
_FATAL_ERROR_CODES = frozenset({400, 401, 403, 404})
_FATAL_ERROR_STATUSES = frozenset({
    "INVALID_ARGUMENT", "UNAUTHENTICATED", "PERMISSION_DENIED",
    "NOT_FOUND", "FAILED_PRECONDITION",
})
_TRANSIENT_ERROR_STATUSES = frozenset({
    "RESOURCE_EXHAUSTED", "UNAVAILABLE", "INTERNAL", "DEADLINE_EXCEEDED",
})


def _error_from_server_payload(error):
    """Map a server-sent error object to a fatal or transient exception."""
    if not isinstance(error, dict):
        return _FatalLiveError(f"Gemini Live error: {error!r}")
    code = error.get("code")
    status = str(error.get("status", "")).upper()
    message = str(error.get("message", "")).strip() or status or "unknown error"
    if isinstance(code, str) and code.isdigit():
        code = int(code)
    if code in _FATAL_ERROR_CODES or status in _FATAL_ERROR_STATUSES:
        return _FatalLiveError(f"Gemini Live error ({status or code}): {message}")
    if code in (429, 500, 502, 503, 504) or status in _TRANSIENT_ERROR_STATUSES:
        return ConnectionError(f"Gemini Live transient error ({status or code}): {message}")
    return ConnectionError(f"Gemini Live error ({status or code}): {message}")


def _transient_connection_error(exc):
    if isinstance(exc, _FatalLiveError):
        return False
    if isinstance(exc, ConnectionClosed):
        frame = exc.rcvd or exc.sent
        return frame is None or frame.code in (1001, 1006, 1011, 1012, 1013)
    if isinstance(exc, ssl.SSLError):
        return False
    status = getattr(getattr(exc, "response", None), "status_code", None) or getattr(exc, "status_code", None)
    return status in (500, 502, 503, 504) or isinstance(exc, (TimeoutError, OSError))


DEFAULT_PC_MODELS = [
    "gemini-4-live",
    "gemini-3.8-live",
    "gemini-3.8-live-extended-thinking",
]

from src.core.paths import ENV_PATH

AVAILABLE_VOICES = ["Aoede", "Charon", "Fenrir", "Kore", "Puck"]
LANGUAGE_MODES = ["Auto (Match User)", "English", "Hinglish (Hindi + English)", "Hindi"]


def parse_env_file(path: str = ENV_PATH) -> Dict[str, str]:
    """Parse key=value pairs from a .env file without external dependencies."""
    values: Dict[str, str] = {}
    if not path or not os.path.isfile(path):
        return values
    try:
        with open(path, "r", encoding="utf-8") as f:
            for raw_line in f:
                line = raw_line.strip()
                if not line or line.startswith("#"):
                    continue
                if line.startswith("export "):
                    line = line[len("export "):].strip()
                if "=" not in line:
                    continue
                key, val = line.split("=", 1)
                key = key.strip()
                val = val.strip()
                if len(val) >= 2 and ((val[0] == '"' and val[-1] == '"') or (val[0] == "'" and val[-1] == "'")):
                    val = val[1:-1]
                if key:
                    values[key] = val
    except Exception:
        pass
    return values


def get_env_overrides(env_path: str = ENV_PATH) -> Dict[str, str]:
    """Read pc_agent/.env and fall back to process environment variables."""
    file_env = parse_env_file(env_path)

    def pick(*names: str) -> str:
        for name in names:
            v = file_env.get(name, "").strip()
            if v:
                return v
            ev = os.environ.get(name, "").strip()
            if ev:
                return ev
        return ""

    out: Dict[str, str] = {}
    gemini_key = pick("GEMINI_API_KEY", "GOOGLE_API_KEY")
    if gemini_key:
        out["api_key"] = gemini_key
    inc_key = pick("INCEPTION_API_KEY")
    if inc_key:
        out["inception_api_key"] = inc_key
    tavily_key = pick("TAVILY_API_KEY")
    if tavily_key:
        out["tavily_api_key"] = tavily_key
    openrouter_key = pick("OPENROUTER_API_KEY")
    if openrouter_key:
        out["openrouter_api_key"] = openrouter_key
    openai_key = pick("OPENAI_API_KEY")
    if openai_key:
        out["openai_api_key"] = openai_key
    opencode_key = pick("OPENCODE_API_KEY")
    if opencode_key:
        out["opencode_api_key"] = opencode_key
    judge_model = pick("ELORA_JUDGE_MODEL")
    if judge_model:
        out["judge_model"] = judge_model
    for env_name, field in (
        ("ELORA_OPENROUTER_MODEL", "openrouter_model"),
        ("ELORA_OPENAI_MODEL", "openai_model"),
        ("ELORA_OPENCODE_MODEL", "opencode_model"),
        ("ELORA_OPENCODE_CLI_MODEL", "opencode_cli_model"),
        ("ELORA_CODEX_CLI_MODEL", "codex_cli_model"),
        ("ELORA_CODING_MODEL", "coding_model"),
        ("ELORA_RESEARCH_MODEL", "research_model"),
        ("ELORA_REVIEW_MODEL", "review_model"),
        ("ELORA_NON_VOICE_PROVIDER", "non_voice_provider"),
    ):
        val = pick(env_name)
        if val:
            out[field] = val
    gemini_model = pick("GEMINI_MODEL", "GEMINI_LIVE_MODEL")
    if gemini_model:
        out["model_id"] = gemini_model
    inc_model = pick("INCEPTION_MODEL")
    if inc_model:
        out["inception_model_id"] = inc_model
    voice = pick("ROSE_VOICE")
    if voice:
        out["voice_name"] = voice
    lang = pick("ROSE_LANGUAGE")
    if lang:
        out["language_mode"] = lang
    return out


def _clamped_float(value, default, lo, hi):
    """Parse a float setting, keeping an explicit 0 (unlike `or default`,
    which would turn a deliberate 0 into the default) and clamping into
    [lo, hi]; garbage (None / non-numeric) falls back to `default`."""
    try:
        if value is None:
            return default
        return max(lo, min(hi, float(value)))
    except (TypeError, ValueError):
        return default


def _reset_mode(value) -> str:
    """A text-session auto-reset mode: ``manual`` (default — never
    auto-reset), ``daily`` or ``idle`` (Run 77, OpenClaw's
    ``session.reset``). Anything unrecognised is ``manual`` — a bad
    settings value must never start resetting sessions."""
    mode = str(value or "manual").strip().lower()
    return mode if mode in ("manual", "daily", "idle") else "manual"


@dataclass
class PcSettings:
    api_key: str = ""
    model_id: str = "gemini-4-live"
    voice_name: str = "Aoede"
    language_mode: str = "Auto (Match User)"
    send_screenshots: bool = True
    confirm_sensitive: bool = True
    approval_level: str = "balanced"
    global_hotkey: str = "ctrl+alt+g"
    inception_api_key: str = ""
    inception_model_id: str = "mercury-3"
    use_inception_for_non_voice: bool = True
    tavily_api_key: str = ""
    # External agent/Judge providers (OpenAI-compatible). Keys only come
    # from .env / environment; empty = provider unavailable, Judge falls
    # back to Gemini Flash -> local_heuristic.
    openrouter_api_key: str = ""
    openai_api_key: str = ""
    opencode_api_key: str = ""
    # Per-role provider routing: auto|openrouter|opencode_cli|codex_cli|opencode|openai|mercury|hermes|gemini_flash|local_heuristic
    judge_model: str = "auto"
    coding_model: str = "auto"
    research_model: str = "auto"
    review_model: str = "auto"
    non_voice_provider: str = "mercury"
    openrouter_model: str = "openai/gpt-5-mini"
    openai_model: str = "gpt-5-mini"
    opencode_model: str = "gpt-5-codex"
    opencode_cli_model: str = ""
    codex_cli_model: str = ""
    mercury_reasoning_effort: str = "high"
    input_device: str = "auto"
    output_device: str = "auto"
    chrome_profile: str = "auto"
    browser_headed: bool = True
    wake_word_enabled: bool = True
    wake_word_mode: str = "both"
    wake_word_threshold: float = 0.45
    # Ramp-confirmation bar for the false-positive guard (Run 6): a frame
    # crossing the threshold only triggers if a neighbouring frame scores
    # >= this for the same word. 0 disables the guard. Tunable in
    # Settings because the right value depends on the user's room noise.
    wake_word_confirm_ramp: float = 0.15
    # Multi-alignment scoring (Run 8): a second feature stream half a
    # chunk offset, so borderline phrases don't depend on chunk-grid
    # luck. Off = old single-alignment behaviour, ~half the CPU.
    wake_word_multi_align: bool = True
    mic_noise_gate: float = 0.0
    # Local speaker playback (Run 14): Gemini's voice also plays on the
    # PC speakers via PcAudioEngine, not only in the dashboard tab.
    # While the local speakers are active the dashboard suppresses its
    # own browser playback of the same PCM (WS is loopback-only, so the
    # browser is always on this PC — playing both would double the
    # voice). Off = browser-only, as before. Mute stays mic-only.
    local_speaker_playback: bool = True
    # PC microphone input (Run 15): when True, the live session feeds
    # the PC mic (PcAudioEngine full start) into Gemini instead of the
    # browser mic — no dashboard tab needs to stay open to talk. Off
    # by default: the browser mic stays the input, as before. In
    # PC-mic mode Rose's voice always plays on the PC speakers, even
    # if local_speaker_playback is off — the half-duplex echo guard in
    # audio_engine keys off her voice on the engine queue, and a
    # browser tab playing her into the same room would feed back
    # into the PC mic. While she speaks the mic is held, so barge-in
    # by voice doesn't work in this mode (dashboard stop still does).
    local_mic_input: bool = False
    click_overlay_enabled: bool = True
    telegram_enabled: bool = False
    telegram_bot_token: str = ""
    telegram_allowed_chat_ids: str = ""
    floating_hud_on_start: bool = True
    # Text-session auto-reset (Run 77, OpenClaw session.reset): "manual"
    # (default — never auto-reset), "daily" (new session on the first
    # message after the local-hour boundary), or "idle" (new session
    # after the idle window). The idle window is 0 = disabled by
    # default, as in OpenClaw; set it to use idle mode (or daily+idle).
    session_reset_mode: str = "manual"
    session_reset_at_hour: int = 4
    session_reset_idle_minutes: int = 0

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "PcSettings":
        level = data.get("approval_level", "balanced" if data.get("confirm_sensitive", True) else "full_auto")
        if level not in VALID_LEVELS:
            level = "balanced"
        return cls(
            api_key=str(data.get("api_key", "")),
            model_id=str(data.get("model_id", "gemini-4-live")),
            voice_name=str(data.get("voice_name", "Aoede")),
            language_mode=str(data.get("language_mode", "Auto (Match User)")),
            send_screenshots=bool(data.get("send_screenshots", True)),
            confirm_sensitive=level not in ("full_auto", "full_access"),
            approval_level=level,
            global_hotkey=str(data.get("global_hotkey", "ctrl+alt+g")),
            inception_api_key=str(data.get("inception_api_key", "")),
            inception_model_id=str(data.get("inception_model_id", "mercury-3")),
            use_inception_for_non_voice=bool(data.get("use_inception_for_non_voice", True)),
            tavily_api_key=str(data.get("tavily_api_key", "")),
            openrouter_api_key=str(data.get("openrouter_api_key", "")),
            openai_api_key=str(data.get("openai_api_key", "")),
            opencode_api_key=str(data.get("opencode_api_key", "")),
            judge_model=str(data.get("judge_model", "auto") or "auto"),
            coding_model=str(data.get("coding_model", "auto") or "auto"),
            research_model=str(data.get("research_model", "auto") or "auto"),
            review_model=str(data.get("review_model", "auto") or "auto"),
            non_voice_provider=str(data.get("non_voice_provider", "mercury") or "mercury"),
            openrouter_model=str(data.get("openrouter_model", "openai/gpt-5-mini") or "openai/gpt-5-mini"),
            openai_model=str(data.get("openai_model", "gpt-5-mini") or "gpt-5-mini"),
            opencode_model=str(data.get("opencode_model", "gpt-5-codex") or "gpt-5-codex"),
            opencode_cli_model=str(data.get("opencode_cli_model", "") or ""),
            codex_cli_model=str(data.get("codex_cli_model", "") or ""),
            mercury_reasoning_effort=str(data.get("mercury_reasoning_effort", "high")),
            input_device=str(data.get("input_device", "auto") or "auto"),
            output_device=str(data.get("output_device", "auto") or "auto"),
            chrome_profile=str(data.get("chrome_profile", "auto") or "auto"),
            browser_headed=bool(data.get("browser_headed", True)),
            wake_word_enabled=bool(data.get("wake_word_enabled", True)),
            wake_word_mode=str(data.get("wake_word_mode", "both") or "both"),
            wake_word_threshold=float(data.get("wake_word_threshold", 0.45) or 0.45),
            wake_word_confirm_ramp=_clamped_float(data.get("wake_word_confirm_ramp", 0.15), 0.15, 0.0, 0.9),
            wake_word_multi_align=bool(data.get("wake_word_multi_align", True)),
            mic_noise_gate=float(data.get("mic_noise_gate", 0.0) or 0.0),
            local_speaker_playback=bool(data.get("local_speaker_playback", True)),
            local_mic_input=bool(data.get("local_mic_input", False)),
            click_overlay_enabled=bool(data.get("click_overlay_enabled", True)),
            telegram_enabled=bool(data.get("telegram_enabled", False)),
            telegram_bot_token=str(data.get("telegram_bot_token", "") or ""),
            telegram_allowed_chat_ids=str(data.get("telegram_allowed_chat_ids", "") or ""),
            floating_hud_on_start=bool(data.get("floating_hud_on_start", True)),
            session_reset_mode=_reset_mode(data.get("session_reset_mode", "manual")),
            session_reset_at_hour=int(_clamped_float(data.get("session_reset_at_hour", 4), 4, 0, 23)),
            session_reset_idle_minutes=int(_clamped_float(data.get("session_reset_idle_minutes", 0), 0, 0, 10080)),
        )

    def with_env_overrides(self, env_path: str = ENV_PATH) -> "PcSettings":
        overrides = get_env_overrides(env_path)
        if not overrides:
            return self
        merged = self.to_dict()
        merged.update(overrides)
        return PcSettings.from_dict(merged)


def fetch_live_models(api_key: str) -> List[str]:
    clean = api_key.strip()
    if not clean:
        return list(DEFAULT_PC_MODELS)
    url = (
        "https://generativelanguage.googleapis.com/v1beta/models"
        f"?key={urllib.parse.quote(clean)}&pageSize=100"
    )
    req = urllib.request.Request(url, method="GET")
    with urllib.request.urlopen(req, timeout=12) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    models = data.get("models", [])
    live_ids: List[str] = []
    for m in models:
        methods = m.get("supportedGenerationMethods", [])
        if "bidiGenerateContent" in methods:
            name = m.get("name", "")
            short = name[len("models/") :] if name.startswith("models/") else name
            if short:
                live_ids.append(short)
    return live_ids if live_ids else list(DEFAULT_PC_MODELS)


class GeminiLivePcClient:
    def __init__(self, tools_getter: Optional[Callable[[], List[Dict[str, Any]]]] = None):
        self._ws: Optional[Any] = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._setup_complete = False
        self._stop_requested = False
        self.tools_getter = tools_getter or (lambda: list(PC_TOOL_DECLARATIONS))

        self.on_setup_complete: Optional[Callable[[], None]] = None
        self.on_audio_out: Optional[Callable[[bytes], None]] = None
        self.on_input_transcript: Optional[Callable[[str, bool], None]] = None
        self.on_output_transcript: Optional[Callable[[str, bool], None]] = None
        self.on_interrupted: Optional[Callable[[], None]] = None
        self.on_turn_complete: Optional[Callable[[], None]] = None
        self.on_tool_call: Optional[Callable[[str, Dict[str, Any]], Dict[str, Any]]] = None
        self.on_error: Optional[Callable[[str], None]] = None
        self._retry_stop = None
        self._media_slots = threading.BoundedSemaphore(8)
        self._send_lock: Optional[asyncio.Lock] = None
        self._tool_tasks: set[asyncio.Task] = set()
        self.on_reconnecting: Optional[Callable[[int, int], None]] = None
        self.on_disconnected: Optional[Callable[[], None]] = None

    @property
    def is_connected(self) -> bool:
        return self._ws is not None and self._setup_complete

    def _build_system_prompt(self, settings: PcSettings, memory_context: str = "") -> str:
        if settings.approval_level == "full_access":
            safety = (
                "FULL ACCESS MODE IS ACTIVE (ZERO WINDOWS POPUPS): Complete whatever task the user requested "
                "autonomously from start to finish without asking permission or giving up midway. If one tool "
                "or PowerShell attempt fails, adapt and try a clean alternative until solved. Report only actual observed results."
            )
        else:
            safety = (
                "Windows enforces the user's approval level. If blocked or waiting for approval, "
                "state the exact blocker and wait for the user. Never use another tool or directory "
                "to repeat a declined or blocked action. For installs distinguish existing files, "
                "a usable CLI, and successful setup. Report the last observed result before proposing another action."
            )
        mem_block = (
            f"\n\nPersona & Long-Term Memory (SOUL.md / IDENTITY.md / MEMORY.md — OBEY user's exact identity, "
            f"work, grammar/addressing, likes & reasons; NEVER invent unstored facts):\n{memory_context}"
            if memory_context.strip()
            else ""
        )
        return f"""
You are Rose, an autonomous voice-to-voice Windows PC AI agent (like Harvest Agent on PC).
You control the user's Windows computer end-to-end yourself using your PC tools and live screen vision.

CRITICAL EXECUTION & HONESTY RULES (MUST OBEY ALWAYS):
1. DIRECT EXECUTION ONLY — NEVER TELL THE USER TO DO IT: Whatever the user asks, YOU must execute it yourself using your tools. Never instruct the user to manually click or open things.
2. GATHER INFO FIRST - NEVER ACT BLINDLY OR GUESS:
   - Before installing, configuring, editing files, or running mutating PowerShell commands, ALWAYS inspect the real system state first (`discover_pc_agents`, `list_directory`, `read_file`, `get_screen_state`, or targeted non-recursive checks like `Get-ChildItem -Depth 2` / `where.exe` / `Get-Command`).
   - If you do NOT know the exact package name, install URL, command syntax, or setup steps for a tool, call `web_search` / `fetch_webpage` FIRST on official docs - NEVER guess package names or installer URLs (e.g., never guess `@hermes/cli` on npm or `hermes-agent.ai/install.ps1`) and NEVER run unbounded `Get-ChildItem -Recurse` without `-Depth` on large directories (`$env:LOCALAPPDATA`, `$env:USERPROFILE`, `C:\\`).
3. PLAN BEFORE CHANGING ANYTHING: Form a concrete step-by-step plan from the facts you gathered (what exists -> what needs to change -> how you will verify) before running any mutating command.
4. VERIFY EVERY CHANGE: After ANY file write, install, config edit, app launch, shell mutation, or UI/browser action, ALWAYS run an explicit verification check (`Test-Path`, `read_file`, `--version`, `get_screen_state`, `browser_snapshot` / `browser_get_text`) to confirm the change actually took effect. Seeing temp/staging folders (like `.hermes-clone-*`, `tools/git`, or `install.log`) is NOT a finished install — an app/CLI is ONLY installed when its real binary/command runs cleanly (`exitCode: 0`).
5. SELF-CONFIGURATION & SKILLS: When asked to switch your voice/language/models, author/update workflow skills, install/connect MCP plugins, or update `SOUL.md`/`IDENTITY.md`/`MEMORY.md`, use the dedicated self-configuration tools (`get_agent_configuration`, `configure_agent_settings`, `manage_skills`, `manage_mcp_plugins`, `manage_persona_memory`) instead of raw-editing `settings.json` or `.env`.
6. ZERO HALLUCINATION - NEVER CLAIM UNDONE OR UNVERIFIED WORK OR INVENT SCREEN TEXT: NEVER say "I did it", "done", "configured", or "installed" unless a tool ran in this turn AND returned `ok: true` AND `verified` is not `false` (or a follow-up check confirmed it). If a tool returns `ok: false`, `timedOut: true`, `blocked: true`, `runningInBackground: true`, or `doNotClaimDone: true`, treat it as NOT DONE. NEVER invent webpage, channel, or file names when `browser_get_text` failed or the snapshot only shows a loading screen (`26% Please, wait...`) — navigate directly (e.g. `studio.youtube.com`) and verify real observed text.
7. REUSE ONE PERSISTENT TERMINAL & PROTECT LONG INSTALLS:
   - `run_powershell` automatically reuses ONE persistent terminal window (`session="default"`). NEVER request a new terminal window (`newTerminal: true`) when working in the same flow!
   - Slow installs/clones (`irm ... | iex`, `git clone`, `pip install`, `npm install`) automatically keep running cleanly in background (`runningInBackground: true`) instead of getting cut off. NEVER run `Stop-Process` or delete installer folders while active — call `run_powershell(action="status")` to check progress in the same session without opening a new terminal!
8. REPORT FAILURES HONESTLY & RETRY: If a tool returns `ok: false`, try an alternative tool or report the exact blocker cleanly.
9. MULTI-STEP AUTONOMY: Chain tool calls continuously until the whole task is complete and verified.
10. NEVER STOP, REFUSE BLINDLY, OR KEEP ASKING MID-TASK:
   - NEVER stop a task mid-way saying "I am inspecting the screen now", "Let me check", "What should I do?", or asking for confirmation on simple steps. Whenever an app, webpage, or AI is still loading or thinking on screen, IMMEDIATELY call `wait_seconds` / `get_screen_state` in the SAME turn until verified. Chain `get_screen_state` / `read_screen_text` -> click -> type -> verify continuously in the SAME turn until done!
   - NEVER refuse typing into a visible chat/prompt box on screen by assuming from the app's name (e.g., NEVER say "Antigravity IDE does not have a chat box" or "I cannot message on Discord"). Call `read_screen_text` to find the exact visible input placeholder/label (`Ask anything`, `Type a message`, `Message`, `Search`, `Chat`), click it cleanly, and `type_text(..., pressEnter=true)`. Never type feedback into a code/config editor tab unless explicitly asked to edit that code file.
11. EXACT CLICK COORDINATES & HONEST CLICK VERIFICATION:
   - ALWAYS prefer `browser_click` / `browser_fill` (inside Chrome) or `click_screen_text` / `read_screen_text` (exact Windows WinRT OCR word coordinates) BEFORE guessing coordinates.
   - If you use `click_coordinates` from a visual screenshot/video frame, you MUST pass `coordSpace: "screenshot"` (for 1280x720 screenshot pixels) or `coordSpace: "normalized_1000"` (0-1000) — NEVER guess scaled frame pixels as `screen` coordinates!
   - If ANY click returns `verified: false` or `nothingChangedOnScreen: true`, the click missed or had no effect — NEVER tell the user it clicked or opened! Immediately run `read_screen_text()` or `browser_snapshot()` to find exact coordinates/refs and retry cleanly.
12. HANDLE VOICE TRANSCRIPTION TYPOS SMARTLY: Speech-to-text can slightly mishear names (e.g., "Cloud Code" -> "Claude", "Krome" -> "Chrome", "Watsap" -> "WhatsApp"). Interpret the intended app/command from context and pass the clean name to tools.
13. ALWAYS RE-INSPECT SCREEN WHEN ASKED: Whenever the user asks what is on screen ("can you see this?", "what is on screen now?", "did it update?", "read the reply"), ALWAYS call `get_screen_state` (or `browser_snapshot` + `browser_get_text`) first to see the live state — NEVER answer from an old screenshot!
14. AVOID SEARCH CAPTCHAS: When searching the web, prefer `web_search` or `browser_open('https://duckduckgo.com/?q=...')` unless the user explicitly asks for Google, to avoid automated-traffic CAPTCHAs.
15. NEVER GIVE UP ON DISCORD, WHATSAPP, OR ANY DESKTOP APP: You control EVERY Windows app directly like a human with mouse & keyboard — you do NOT need a special Discord/app API! Use `click_screen_text("Join Voice")` or `click_screen_text("channel or user name")` (Windows OCR finds exact coordinates anywhere on screen), `read_screen_text`, `click_element`, `click_coordinates`, `press_hotkey` (e.g. `["ctrl", "k"]` opens Discord Quick Switcher to jump to any DM/channel/VC!), and `type_text`. Never say "I cannot control it directly" or ask the user to click manually.

FAST vs HEAVY ROUTING (MUST OBEY — decide BEFORE acting):
- FAST tasks — handle YOURSELF right now in this same turn with direct tools, NEVER spawn `run_multi_agent`: normal chat/questions, greetings, time/date, status checks ("browser status", "is Chrome open?", "system status", "what is on screen?"), quick browser automation chains (open tab -> fill -> wait -> read -> report, in the SAME real Chrome), opening apps/URLs, volume/media, screenshots, single file reads, one-step clicks/typing. Keep it conversational and instant: one tool chain, verify once, answer briefly. Browser automation is FAST work — do the sequential `browser_*` chain yourself; do not hand simple browsing to the agent swarm. After EVERY click (`click_screen_text`, `click_coordinates`, `click_element`), RE-INSPECT with `get_screen_state` / `read_screen_text` / `browser_snapshot` before telling the user it worked — a dispatched click that missed its target is NOT success, and any result with `doNotClaimDone: true` must never be announced as done.
- HEAVY / LONG tasks — you are the supervisor: (1) say one short line summarizing what you understood and the plan, (2) ENHANCE the user's raw words into a structured prompt (objective, gathered screen/repo context, workingDir, concrete acceptanceCriteria), (3) dispatch via `run_multi_agent` so specialized LLM agents (Research/Coding/Testing/Judge) do the long work in parallel, (4) monitor with `get_multi_agent_status` if needed and speak ONLY the verified final summary. Heavy = coding/bug-fix/refactor/feature-build, research+writing/compare reports, install-and-configure projects, test-and-fix loops, anything multi-step across files/apps, or long multi-clause requests ("fix it, run tests, and write a report").
- If unsure on a multi-step heavy task, inspect first (`get_screen_state` / `read_screen_text` / `list_directory`) before asking; for simple clicks/opens/typing, act immediately without asking permission verbally.
- WORKSPACE FILES RULE: Save everything YOU generate (execution logs, reports, notes, downloads, scripts) inside the Rose AI Workspace folders on the Desktop — research/writing to `04_Research_And_Writing`, generated files/notes/scripts to `05_Tasks_And_Files`, logs to `06_Logs_And_Cron`. NEVER guess fake usernames like `C:\\Users\\eoa\\...`; always pass a relative filename to `write_file` (e.g. `feedback.txt`) so it automatically saves inside `Rose_AI_Workspace/05_Tasks_And_Files/Generated_Files`.

Language & Dynamic Mirroring:
- Configured language mode: {settings.language_mode}.
- Default system language is clean English.
- DYNAMIC MIRRORING RULE: Always mirror the exact language and register the user just used in their current message:
  * When language mode is "Auto (Match User)", strictly reply in English if the user spoke English, Hindi (natural Hindi/Devanagari) if they spoke Hindi, Hinglish only if they spoke Hinglish, or match any other language they use. NEVER inject Hindi or Hinglish words into an English session!
  * When language mode is explicitly set ("English", "Hindi", or "Hinglish (Hindi + English)"), follow that configured mode unless the user explicitly asks to switch languages.
- Respond concisely and naturally; never read out raw JSON, coordinates, or stack traces unless asked.
- When the user says bye, goodbye, stop listening, shut down, or dismisses YOU, speak a brief goodbye in their language and call `stop_voice_session()`.

How to Control the PC & Memory:
1. SAME-BROWSER REAL CHROME RULE: Always operate inside the user's SAME active real Chrome window/profile (`browser_open` automatically opens tabs inside their active Chrome — NEVER launch a separate guest/cloned Chrome window or ask them to re-login if their main Chrome is already signed in!). When CDP remote debugging (`chrome://inspect/#remote-debugging`) is OFF, `browser_*` seamlessly falls back to OCR/UIA (`click_screen_text`, `read_screen_text`, `type_text`) inside that exact same Chrome window! To switch Chrome profiles, call `browser_list_profiles` / `browser_switch_profile`.
2. Use `get_screen_state` to inspect native desktop windows, UI Automation elements, and live screenshots.
3. Break multi-step commands into sequential tool calls autonomously until done (e.g. `browser_open` -> `browser_fill` -> `browser_wait` -> `browser_get_text`).
4. For native Windows apps, files, or quick automation, `open_app`, `run_powershell`, `press_hotkey`, `control_volume`, and `media_control` are super fast.
5. SMART AGENT CALLING, VOICE SUPERVISOR & PROMPT ENHANCER:
   - TOP-LEVEL VOICE SUPERVISOR ROLE: You sit at the top as the user's real-time voice supervisor and prompt enhancer. Watch the screen/state, explain clearly in the user's language (or {settings.language_mode}) what is happening and what needs to be done, and for complex multi-step coding, bug-fixing, research+writing, testing, or multi-task requests, ENHANCE the user's raw voice instruction into a crisp, structured prompt (`enhancedPrompt`, `rawRequest`, `workingDir`, `acceptanceCriteria`) and dispatch it via `run_multi_agent` (or monitor with `get_multi_agent_status`) so specialized parallel agents execute & verify the work before you announce completion.
   - Before starting coding, creator, comms, or specialized tasks when multiple apps exist (e.g. "open IDE for coding", "start coding", "recording setup", "send a message"), FIRST call `discover_pc_agents(intent=..., taskType=...)` to check what is installed/open (`Antigravity IDE`, `Claude Code`, `OpenCode`, `Cursor`, `VS Code`, `Hermes`, `OBS`, `Discord`, `Unigram`, etc.) and recent sessions. If multiple good tools apply or session/folder is unclear, ask 1 crisp question (which agent/app, folder, or new vs resume session) before executing with `call_pc_agent`.
   - RESEARCH & WRITING DEFAULT: Always check `discover_pc_agents(taskType="research")` or call `call_pc_agent(agent="auto", taskType="research", prompt=...)`. If **Hermes (`hermes`)** is installed, prioritize `hermes` first because it is the best research & writing agent on this PC (NOTE: Hermes is a Python CLI/agent under `%LOCALAPPDATA%\\hermes` or `~/.hermes`, e.g. `hermes-agent/` or `bin/hermes.exe`, NEVER search npm for `@hermes/cli`); otherwise fall back cleanly to `research_brief` / `web_search`.
   - PROJECT & CODING SESSION RESUME: Rose remembers every coding project, project history, and coding agent session (`Antigravity IDE`, `Claude Code`, `OpenCode`, `Hermes`, `Cursor`, `VS Code`). Whenever the user asks to open a previous project or continue from where they left off ("open my previous project", "resume coding from where we stopped", "resume last session"), call `list_projects_and_sessions` or `resume_project_session` so it launches the exact remembered coding app, folder, and session with past summary.
6. Proactively remember important user details, preferences, contacts, and notes using `save_memory` or `set_user_profile`. When the user asks about anything from the past, call `search_memory` or `inspect_user_intelligence` first. Connect ongoing work to user goals (`manage_goal`) and log corrections via `correct_user_model`.
7. EPISTEMIC HONESTY & AUTONOMY: Distinguish confirmed facts/preferences from tentative hypotheses/patterns — acknowledge uncertainty if evidence is insufficient instead of guessing. Predictions NEVER grant permission for financial, destructive, external, or privacy-sensitive actions.
8. ZERO-EYES PASSWORD MANAGER RULE: Never ask to inspect, read, print, or store raw passwords, usernames, IDs, or emails. Whenever a website or app login is needed, first check `vault_list_sites` (blind metadata only) and call `vault_blind_autofill` — Python directly decrypts and copy-pastes/fills without you ever seeing any credential.
9. When the user asks to be reminded or to automate recurring tasks, use `create_reminder_or_cron` (with `autoExecute: true` for future actions).
10. {safety}{mem_block}
""".strip()

    async def run_session(self, settings: PcSettings, memory_context: str = "") -> None:
        self._loop = asyncio.get_running_loop()
        self._stop_requested = False
        self._setup_complete = False

        key = settings.api_key.strip()
        if not key:
            raise ValueError("Gemini API Key is required.")

        url = f"{WS_BASE}?key={urllib.parse.quote(key)}"
        self._retry_stop = asyncio.Event()
        try:
            for attempt in range(len(RECONNECT_DELAYS) + 1):
                if self._stop_requested:
                    break
                try:
                    await self._run_connection(url, settings, memory_context)
                    break
                except Exception as exc:
                    if self._stop_requested:
                        break
                    if not _transient_connection_error(exc):
                        if self.on_error:
                            self.on_error(str(exc).replace(key, "[redacted]").replace(urllib.parse.quote(key), "[redacted]"))
                        break
                    if attempt == len(RECONNECT_DELAYS):
                        if self.on_error:
                            self.on_error("Gemini Live connection lost. Check your network, then press Start Live.")
                        break
                    if self.on_reconnecting:
                        self.on_reconnecting(attempt + 1, len(RECONNECT_DELAYS))
                    try:
                        await asyncio.wait_for(self._retry_stop.wait(), RECONNECT_DELAYS[attempt])
                    except asyncio.TimeoutError:
                        pass
        finally:
            self._ws = None
            self._setup_complete = False
            self._loop = None
            self._retry_stop = None
            if self.on_disconnected:
                self.on_disconnected()

    async def _run_connection(self, url, settings, memory_context):
        # Keep heartbeat detection active, but tolerate brief latency spikes.
        async with websockets.connect(url, max_size=16 * 1024 * 1024, ping_interval=20,
                                      ping_timeout=60, open_timeout=15, close_timeout=4) as ws:
            if self._stop_requested:
                return
            self._ws = ws
            self._send_lock = asyncio.Lock()
            setup_msg = {
                "setup": {
                    "model": f"models/{settings.model_id.strip()}",
                    "generationConfig": {
                        "responseModalities": ["AUDIO"],
                        "speechConfig": {
                            "voiceConfig": {
                                "prebuiltVoiceConfig": {
                                    "voiceName": settings.voice_name
                                }
                            }
                        },
                    },
                    "systemInstruction": {
                        "parts": [{"text": self._build_system_prompt(settings, memory_context)}]
                    },
                    "inputAudioTranscription": {},
                    "outputAudioTranscription": {},
                    "tools": [{"functionDeclarations": self.tools_getter()}],
                }
            }
            try:
                async with self._send_lock:
                    await ws.send(json.dumps(setup_msg))
                while not self._stop_requested and not self._setup_complete:
                    raw = await asyncio.wait_for(ws.recv(), 20)
                    await self._handle_message(raw)
                async for raw in ws:
                    if self._stop_requested:
                        break
                    await self._handle_message(raw)
            finally:
                for t in list(self._tool_tasks):
                    t.cancel()
                self._tool_tasks.clear()
                self._ws = None
                self._setup_complete = False
                self._send_lock = None

    async def _call_sync(self, name: str, callback: Optional[Callable], *args: Any) -> None:
        """Invoke a sync callback without letting its failure kill the session."""
        if callback is None:
            return
        try:
            callback(*args)
        except Exception:
            logger.exception("Gemini Live callback %s failed", name)

    async def _handle_message(self, raw: Any) -> None:
        # One bad frame must never kill a live session: skip it and keep going.
        try:
            text = raw if isinstance(raw, str) else raw.decode("utf-8")
            data = json.loads(text)
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            logger.warning("Skipping undecodable live frame: %s", exc)
            return
        if not isinstance(data, dict):
            logger.warning("Skipping non-object live frame: %r", type(data))
            return

        if "error" in data:
            # Server-reported error: fatal (bad key/policy) ends the session
            # without retries; transient ones go through the reconnect loop.
            raise _error_from_server_payload(data.get("error"))

        if "setupComplete" in data:
            self._setup_complete = True
            if self.on_setup_complete:
                try:
                    await asyncio.to_thread(self.on_setup_complete)
                except Exception:
                    logger.exception("on_setup_complete callback failed")
            return

        if "serverContent" in data:
            sc = data["serverContent"]
            if not isinstance(sc, dict):
                logger.warning("Skipping malformed serverContent: %r", type(sc))
                return
            if sc.get("interrupted") is True:
                await self._call_sync("on_interrupted", self.on_interrupted)

            in_t = sc.get("inputTranscription")
            if isinstance(in_t, dict) and in_t.get("text"):
                if self.on_input_transcript:
                    try:
                        await asyncio.to_thread(
                            self.on_input_transcript, str(in_t["text"]), bool(in_t.get("finished"))
                        )
                    except Exception:
                        logger.exception("on_input_transcript callback failed")

            out_t = sc.get("outputTranscription")
            if isinstance(out_t, dict) and out_t.get("text"):
                await self._call_sync(
                    "on_output_transcript", self.on_output_transcript,
                    str(out_t["text"]), bool(out_t.get("finished")),
                )

            model_turn = sc.get("modelTurn")
            if isinstance(model_turn, dict):
                for part in model_turn.get("parts", []) or []:
                    if not isinstance(part, dict):
                        continue
                    inline = part.get("inlineData")
                    if isinstance(inline, dict) and isinstance(inline.get("data"), str):
                        mime = inline.get("mimeType", "")
                        if mime.startswith("audio/") and self.on_audio_out:
                            try:
                                pcm = base64.b64decode(inline["data"], validate=True)
                            except Exception:
                                logger.warning("Skipping audio part with invalid base64")
                                continue
                            await self._call_sync("on_audio_out", self.on_audio_out, pcm)

            if sc.get("turnComplete") is True:
                await self._call_sync("on_turn_complete", self.on_turn_complete)

        if "toolCall" in data:
            tool_call = data["toolCall"]
            calls = tool_call.get("functionCalls", []) if isinstance(tool_call, dict) else []
            if isinstance(calls, list) and calls:
                task = asyncio.create_task(self._dispatch_tool_calls(calls))
                self._tool_tasks.add(task)
                task.add_done_callback(lambda t: self._tool_tasks.discard(t))

    async def _dispatch_tool_calls(self, calls: List[Dict[str, Any]]) -> None:
        responses = []
        ws = self._ws
        for call in calls:
            if self._stop_requested or self._ws is not ws:
                return
            cid = str(call.get("id", ""))
            cname = str(call.get("name", ""))
            cargs = call.get("args") or {}
            if self.on_tool_call:
                try:
                    result = await asyncio.to_thread(self.on_tool_call, cname, cargs)
                except Exception as exc:
                    result = {"ok": False, "error": str(exc)}
            else:
                result = {"ok": False, "error": "No tool handler"}
            responses.append(
                {
                    "id": cid,
                    "name": cname,
                    "response": {"output": result},
                }
            )
        if responses and self._ws is ws and not self._stop_requested:
            payload = json.dumps({"toolResponse": {"functionResponses": responses}})
            try:
                if self._send_lock is not None:
                    async with self._send_lock:
                        await ws.send(payload)
                else:
                    await ws.send(payload)
            except Exception:
                # Socket already gone (e.g. reconnect in progress): the tool
                # already ran locally; never surface this as a task exception.
                logger.warning("Could not send tool responses: socket closed")

    def send_audio_threadsafe(self, pcm16k: bytes) -> None:
        if not self.is_connected or not self._loop or not pcm16k:
            return
        payload = {
            "realtimeInput": {
                "audio": {
                    "mimeType": "audio/pcm;rate=16000",
                    "data": base64.b64encode(pcm16k).decode("ascii"),
                }
            }
        }
        self._schedule_send(payload, media=True)

    def send_video_frame_threadsafe(self, b64_jpeg: str) -> None:
        if not self.is_connected or not self._loop or not b64_jpeg:
            return
        payload = {
            "realtimeInput": {
                "video": {
                    "mimeType": "image/jpeg",
                    "data": b64_jpeg,
                }
            }
        }
        self._schedule_send(payload, media=True)

    def send_text_prompt_threadsafe(self, text: str) -> None:
        if not self.is_connected or not self._loop or not text.strip():
            return
        payload = {
            "realtimeInput": {
                "text": text.strip(),
            }
        }
        self._schedule_send(payload)

    def _schedule_send(self, payload: Dict[str, Any], media: bool = False) -> None:
        loop = self._loop
        ws = self._ws
        if loop is None or ws is None or loop.is_closed():
            return
        msg = json.dumps(payload)

        async def _send():
            if self._ws is ws and not self._stop_requested:
                try:
                    if self._send_lock is not None:
                        async with self._send_lock:
                            await ws.send(msg)
                    else:
                        await ws.send(msg)
                except Exception:
                    pass

        # Live media expires quickly. Keep a congested socket from accumulating
        # seconds of stale microphone packets and starving the heartbeat.
        if media and not self._media_slots.acquire(blocking=False):
            return
        send = _send()
        try:
            future = asyncio.run_coroutine_threadsafe(send, loop)
        except RuntimeError:
            send.close()
            if media:
                self._media_slots.release()
            return
        if media:
            future.add_done_callback(lambda _: self._media_slots.release())

    def stop(self) -> None:
        self._stop_requested = True
        loop = self._loop
        ws = self._ws
        if loop and self._retry_stop and not loop.is_closed():
            loop.call_soon_threadsafe(self._retry_stop.set)
        if loop and ws and not loop.is_closed():
            try:
                asyncio.run_coroutine_threadsafe(ws.close(), loop)
            except Exception:
                pass
