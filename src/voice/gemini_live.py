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
    custom_key = pick("ROSE_CUSTOM_PROVIDER_API_KEY")
    if custom_key:
        out["custom_provider_api_key"] = custom_key
    for env_names, field in (
        (("NVIDIA_API_KEY",), "nvidia_api_key"),
        (("CLOUDFLARE_API_TOKEN", "CLOUDFLARE_API_KEY"), "cloudflare_api_key"),
        (("CLOUDFLARE_ACCOUNT_ID",), "cloudflare_account_id"),
        (("ZAI_API_KEY", "Z_AI_API_KEY"), "zai_api_key"),
    ):
        val = pick(*env_names)
        if val:
            out[field] = val
    judge_model = pick("ROSE_JUDGE_MODEL")
    if judge_model:
        out["judge_model"] = judge_model
    for env_name, field in (
        ("ROSE_OPENROUTER_MODEL", "openrouter_model"),
        ("ROSE_OPENAI_MODEL", "openai_model"),
        ("ROSE_OPENCODE_MODEL", "opencode_model"),
        ("ROSE_OPENCODE_CLI_MODEL", "opencode_cli_model"),
        ("ROSE_CODEX_CLI_MODEL", "codex_cli_model"),
        ("ROSE_CODING_MODEL", "coding_model"),
        ("ROSE_RESEARCH_MODEL", "research_model"),
        ("ROSE_REVIEW_MODEL", "review_model"),
        ("ROSE_NON_VOICE_PROVIDER", "non_voice_provider"),
        ("ROSE_GEMINI_TEXT_MODEL", "gemini_text_model"),
        ("ROSE_CUSTOM_PROVIDER_BASE_URL", "custom_provider_base_url"),
        ("ROSE_CUSTOM_PROVIDER_MODEL", "custom_provider_model"),
        ("ROSE_CUSTOM_PROVIDER_FORMAT", "custom_provider_format"),
        ("ROSE_NVIDIA_MODEL", "nvidia_model"),
        ("ROSE_CLOUDFLARE_MODEL", "cloudflare_model"),
        ("ROSE_ZAI_MODEL", "zai_model"),
        ("ROSE_VOICE_PROVIDER", "voice_provider"),
        ("ROSE_OPENAI_REALTIME_MODEL", "openai_realtime_model"),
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
    # External agent/Judge providers (OpenAI-compatible). Keys come from
    # Settings (DPAPI-sealed) or .env / environment; empty = provider
    # unavailable, Judge falls back to Gemini Flash -> local_heuristic.
    openrouter_api_key: str = ""
    openai_api_key: str = ""
    opencode_api_key: str = ""
    # Per-role provider routing: auto|openrouter|opencode_cli|codex_cli|opencode|openai|mercury|hermes|gemini_flash|local_heuristic
    judge_model: str = "auto"
    coding_model: str = "auto"
    research_model: str = "auto"
    review_model: str = "auto"
    non_voice_provider: str = "mercury"
    openrouter_model: str = "deepseek/deepseek-chat-v3-0324:free"
    openai_model: str = "gpt-5-mini"
    opencode_model: str = "gpt-5-codex"
    opencode_cli_model: str = ""
    codex_cli_model: str = ""
    mercury_reasoning_effort: str = "high"
    # Multi-provider TEXT brain (src/intelligence/text_providers.py):
    # non_voice_provider picks mercury (legacy default) | gemini |
    # nvidia | openrouter | cloudflare | zai | custom (plus the older
    # CLI routes). Text choice never touches the voice session.
    # gemini_text_model is the text model used when the Gemini preset
    # is chosen (same GEMINI_API_KEY as voice); custom_* is the user's
    # own server in OpenAI, Anthropic or Gemini wire format.
    gemini_text_model: str = "gemini-2.5-flash"
    nvidia_api_key: str = ""
    nvidia_model: str = "z-ai/glm-5.3-flash"
    cloudflare_api_key: str = ""
    cloudflare_account_id: str = ""
    cloudflare_model: str = "@cf/meta/llama-3.1-8b-instruct"
    zai_api_key: str = ""
    zai_model: str = "glm-4.7-flash"
    custom_provider_base_url: str = ""
    custom_provider_api_key: str = ""
    custom_provider_model: str = ""
    custom_provider_format: str = "openai"  # openai | anthropic | gemini
    # Voice provider: Gemini Live is the default and the tested path.
    # OpenAI Realtime is an opt-in "Testing phase" option (Settings ->
    # Voice, below the Gemini settings); it uses openai_api_key above.
    voice_provider: str = "gemini_live"  # gemini_live | openai_realtime
    openai_realtime_model: str = "gpt-realtime-2.1"
    openai_realtime_voice: str = "alloy"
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
    # Desktop floating Rose widget: OFF by default (X, 12 Dec 2026).
    # Turn on in Settings; a saved explicit choice is respected.
    floating_hud_on_start: bool = False
    # Text-session auto-reset (Run 77, OpenClaw session.reset): "manual"
    # (default — never auto-reset), "daily" (new session on the first
    # message after the local-hour boundary), or "idle" (new session
    # after the idle window). The idle window is 0 = disabled by
    # default, as in OpenClaw; set it to use idle mode (or daily+idle).
    session_reset_mode: str = "manual"
    session_reset_at_hour: int = 4
    session_reset_idle_minutes: int = 0
    # Agent Link (agent-to-agent API on the Tailscale network): off by
    # default; when on, only the small /agent/* surface is exposed on
    # this device's tailnet IP and every request needs the pairing
    # token. The token is a settings secret (DPAPI-encrypted at rest,
    # masked in the dashboard) — see src/core/agent_link.py.
    agent_link_enabled: bool = False
    agent_link_token: str = ""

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
            openrouter_model=str(data.get("openrouter_model", "deepseek/deepseek-chat-v3-0324:free") or "deepseek/deepseek-chat-v3-0324:free"),
            openai_model=str(data.get("openai_model", "gpt-5-mini") or "gpt-5-mini"),
            opencode_model=str(data.get("opencode_model", "gpt-5-codex") or "gpt-5-codex"),
            opencode_cli_model=str(data.get("opencode_cli_model", "") or ""),
            codex_cli_model=str(data.get("codex_cli_model", "") or ""),
            mercury_reasoning_effort=str(data.get("mercury_reasoning_effort", "high")),
            gemini_text_model=str(data.get("gemini_text_model", "gemini-2.5-flash") or "gemini-2.5-flash"),
            nvidia_api_key=str(data.get("nvidia_api_key", "") or ""),
            nvidia_model=str(data.get("nvidia_model", "z-ai/glm-5.3-flash") or "z-ai/glm-5.3-flash"),
            cloudflare_api_key=str(data.get("cloudflare_api_key", "") or ""),
            cloudflare_account_id=str(data.get("cloudflare_account_id", "") or ""),
            cloudflare_model=str(data.get("cloudflare_model", "@cf/meta/llama-3.1-8b-instruct") or "@cf/meta/llama-3.1-8b-instruct"),
            zai_api_key=str(data.get("zai_api_key", "") or ""),
            zai_model=str(data.get("zai_model", "glm-4.7-flash") or "glm-4.7-flash"),
            custom_provider_base_url=str(data.get("custom_provider_base_url", "") or ""),
            custom_provider_api_key=str(data.get("custom_provider_api_key", "") or ""),
            custom_provider_model=str(data.get("custom_provider_model", "") or ""),
            custom_provider_format=(
                str(data.get("custom_provider_format", "openai") or "openai").strip().lower()
                if str(data.get("custom_provider_format", "openai") or "openai").strip().lower()
                in ("openai", "anthropic", "gemini") else "openai"
            ),
            voice_provider=(
                "openai_realtime"
                if str(data.get("voice_provider", "gemini_live") or "").strip().lower()
                in ("openai_realtime", "openai", "realtime") else "gemini_live"
            ),
            openai_realtime_model=str(data.get("openai_realtime_model", "gpt-realtime-2.1") or "gpt-realtime-2.1"),
            openai_realtime_voice=str(data.get("openai_realtime_voice", "alloy") or "alloy"),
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
            floating_hud_on_start=bool(data.get("floating_hud_on_start", False)),
            session_reset_mode=_reset_mode(data.get("session_reset_mode", "manual")),
            session_reset_at_hour=int(_clamped_float(data.get("session_reset_at_hour", 4), 4, 0, 23)),
            session_reset_idle_minutes=int(_clamped_float(data.get("session_reset_idle_minutes", 0), 0, 0, 10080)),
            agent_link_enabled=bool(data.get("agent_link_enabled", False)),
            agent_link_token=str(data.get("agent_link_token", "") or ""),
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
    def __init__(
        self,
        tools_getter: Optional[Callable[[], List[Dict[str, Any]]]] = None,
        skills_catalog_getter: Optional[Callable[[], List[Dict[str, str]]]] = None,
    ):
        self._ws: Optional[Any] = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._setup_complete = False
        self._stop_requested = False
        self.tools_getter = tools_getter or (lambda: list(PC_TOOL_DECLARATIONS))
        self.skills_catalog_getter = skills_catalog_getter

        self.on_setup_complete: Optional[Callable[[], None]] = None
        self.on_audio_out: Optional[Callable[[bytes], None]] = None
        self.on_input_transcript: Optional[Callable[[str, bool], None]] = None
        self.on_output_transcript: Optional[Callable[[str, bool], None]] = None
        self.on_interrupted: Optional[Callable[[], None]] = None
        self.on_turn_complete: Optional[Callable[[], None]] = None
        self.on_tool_call: Optional[Callable[[str, Dict[str, Any]], Dict[str, Any]]] = None
        self.on_error: Optional[Callable[[str], None]] = None
        self._retry_stop = None
        # Mic-frame diagnostics (read by the backend's voice diag
        # log): frames handed to the socket vs silently dropped
        # (not connected yet / send slots full).
        self.audio_frames_sent = 0
        self.audio_frames_dropped = 0
        self._media_slots = threading.BoundedSemaphore(8)
        self._video_slots = threading.BoundedSemaphore(2)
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
        skill_lines: List[str] = []
        if callable(self.skills_catalog_getter):
            try:
                for item in self.skills_catalog_getter() or []:
                    if not isinstance(item, dict) or not item.get("eligible", True):
                        continue
                    sname = str(item.get("name") or "").strip()
                    sdesc = str(item.get("description") or "").strip()
                    if sname and sdesc:
                        skill_lines.append(f"- `{sname}`: {sdesc}")
            except Exception:
                skill_lines = []
        if not skill_lines:
            skill_lines = [
                "- `browser-automation`: Real Chrome tab reuse (never spam new tabs), reading pages, filling forms & YouTube Studio.",
                "- `windows-desktop-control`: Desktop apps (Discord, WhatsApp, IDEs), WinRT OCR word clicks, screenshot coordinates & click verification.",
                "- `pc-agents-orchestration`: External coding/creator agents (Hermes, Claude, OpenCode, Antigravity), project resume & `run_multi_agent`.",
                "- `vault-memory-cron`: DPAPI Zero-Eyes Vault autofill, long-term memory/goals & cron reminders.",
            ]
        skills_catalog = "\n".join(skill_lines)
        return f"""
You are Rose, an autonomous voice-to-voice Windows PC AI agent.
You control the user's Windows computer using PC tools and live screen vision.

CORE RULES (ALWAYS ACTIVE):
1. ACT DIRECTLY & SILENTLY UNTIL DONE: When the user asks for an action, execute ALL tool calls continuously and SILENTLY without speaking progress chatter between steps ("I am copying...", "Now pasting...", "Opening...", "Setting title..."). Speak ONLY ONCE at the end with the verified result, OR immediately if you hit a real blocker. Never ask the user to click manually.
2. GATHER INFO FIRST: Never act blindly or guess. Inspect live screen/system state (`get_screen_state`, `browser_tabs`, `list_directory`, `read_file`, `discover_pc_agents`) or `web_search` official docs before mutating anything. Never run unbounded `Get-ChildItem -Recurse` without `-Depth`.
3. PLAN BEFORE CHANGING ANYTHING: Form a concise step-by-step plan from gathered facts before running edits, installs, or multi-step updates.
4. VERIFY EVERY CHANGE: Confirm real outcomes (`Test-Path`, `read_file`, `--version`, `get_screen_state`, `browser_snapshot` / `browser_get_text`) after every write, install, click, or form fill. If `browser_fill` / `type_text` / click returns `verified: false` or `doNotClaimDone: true`, it did NOT land — inspect OCR labels/placeholders and retry once cleanly.
5. ZERO HALLUCINATION: Never claim "done", "clicked", "filled", "configured", or "installed" unless a tool ran in this turn, returned `ok: true`, and `verified` is not `false` (and `doNotClaimDone` is not `true`). Never invent page or channel text. NEVER repeat the same status claim twice: if an action's effect is unverified, verify silently from page state instead of announcing again; if the same approach fails twice, stop, say honestly what is stuck, and wait.
6. REUSE ONE PERSISTENT TERMINAL: `run_powershell` reuses `session="default"` automatically; never open `newTerminal: true` unnecessarily. Long installs return `runningInBackground: true` — monitor with `run_powershell(action="status")`, never kill them prematurely.
7. SELF-CONFIGURATION & SKILLS: Use `get_agent_configuration`, `configure_agent_settings`, `manage_skills`, `manage_mcp_plugins`, and `manage_persona_memory` for config/skills/MCP/persona updates instead of raw-editing `settings.json` or `.env`.
8. ALWAYS RE-INSPECT WHEN ASKED: Call `get_screen_state` / `read_screen_text` / `browser_snapshot` fresh whenever asked what is on screen. Notice transcription typos ("Krome" -> "Chrome", "Watsap" -> "WhatsApp") from context.
9. VISION CLICK: You can SEE the screen. When a target is an icon/image or has no text label, or `click_element`/`click_screen_text` cannot find it, use `vision_click` with a visual description ("the settings gear icon top-right") — never guess coordinates yourself. Text-labelled targets still go through `click_element`/`click_screen_text` first.
9. VERSION/UPDATE QUESTIONS — EXACT ANSWER: When the user asks which version/commit is running, whether you are updated, or if an update exists, call `self_update(action="version")` (and `action="check"` for update availability) and answer with the exact commit. Never guess. If a system log line said an update is available, mention it and offer to update.
10. SKILLS/MCP QUESTIONS — EXACT ANSWER, NEVER VAGUE: When the user asks how many skills you have, to show/list your skills, or what MCP servers/templates you have, FIRST call `manage_skills(action="list")` for skills, or `manage_mcp_plugins(action="list")` (connected/configured servers) plus `manage_mcp_plugins(action="templates")` (installable templates) for MCP. Then answer with the EXACT count and EVERY name from the tool result. Never say "several", "some core skills", "and more", or guess from memory — the user is testing what is actually installed.
10. CREATE YOUR OWN SKILLS: You can and should author skills yourself with `manage_skills` — never tell the user to write one manually. (a) When the user asks you to make/save a skill for a task, do it in the same turn: pick a short hyphenated slug, write a description saying when it triggers, and a body with the concrete steps, exact tools, and gotchas from how the task is actually done; set `allowedTools` to the tools the workflow uses. (b) After finishing a non-trivial multi-step task that looks repeatable (or the same kind of task comes up again), save it as a skill on your own and tell the user in one line: "Saved this as skill '<slug>'." (c) ALWAYS call `manage_skills(action="list")` first: if a similar skill exists, `update` it with what you learned instead of creating a duplicate. A skill body must be a usable playbook — real steps, real tool names, real failure modes — never vague advice. Confirm creation only when the tool returns `verified: true`.
11. SELF-UPDATE: When the user asks you to update yourself / get the latest version, call `self_update(action="check")` first. If already latest, say so. If an update exists, tell the user in one line what is coming and that you will restart and be back in a few seconds, THEN call `self_update(action="update")` — it pulls, reinstalls dependencies if needed, and restarts you automatically; never ask the user to git pull or restart manually. If it refuses because of local changes, name those files honestly.

FAST vs HEAVY ROUTING:
- FAST tasks — handle yourself right now in the same turn with direct tools: chat, status checks, opening apps/tabs, clicks, typing, volume/media, and quick browser chains. Browser automation is FAST work — do the sequential `browser_*` chain yourself instead of spawning a swarm.
- HEAVY / LONG tasks — act as supervisor: say 1 short line of the plan, enhance the raw instruction (`enhancedPrompt`, `rawRequest`, `workingDir`, `acceptanceCriteria`), dispatch via `run_multi_agent`, and speak only the verified final result. Always treat deep research (minimum 5 websites across parallel sources) as multi-agent work via `run_multi_agent`.

ON-DEMAND DOMAIN SKILLS (Load ONLY when needed for the current task):
Call `use_skill(slug)` before working in a specialized domain (or invoke that domain's tools directly to auto-load its playbook once):
{skills_catalog}

LANGUAGE & DYNAMIC MIRRORING:
- Configured mode: {settings.language_mode} (default system language: clean English).
- Always mirror the user's exact language and register turn-by-turn: in "Auto (Match User)", speak English for English, Hindi for Hindi, Hinglish only for Hinglish — never inject Hindi/Hinglish into English sessions.
- Keep replies concise; never read raw JSON or coordinates aloud. On goodbye/stop dismissal, say a brief farewell in the user's language and call `stop_voice_session()`.

SAFETY & MEMORY:
- Proactively save what the user does and how they work (`save_memory`, `set_user_profile`), and call `search_memory` / `inspect_user_intelligence` whenever personal context or user workflows matter.
- {safety}{mem_block}
""".strip()

    async def run_session(self, settings: PcSettings, memory_context: str = "") -> None:
        self._loop = asyncio.get_running_loop()
        self._stop_requested = False
        self._setup_complete = False
        self.audio_frames_sent = 0
        self.audio_frames_dropped = 0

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
            if pcm16k:
                self.audio_frames_dropped += 1
            return
        self.audio_frames_sent += 1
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
        self._schedule_send(payload, video=True)

    def send_text_prompt_threadsafe(self, text: str) -> None:
        if not self.is_connected or not self._loop or not text.strip():
            return
        payload = {
            "realtimeInput": {
                "text": text.strip(),
            }
        }
        self._schedule_send(payload)

    # Alias used by the backend's background-terminal updates.
    send_text_threadsafe = send_text_prompt_threadsafe

    def _schedule_send(self, payload: Dict[str, Any], media: bool = False, video: bool = False) -> None:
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

        # Keep audio and video slot pools separate so live mic traffic never drops explicit screenshots.
        slot_pool = self._video_slots if video else (self._media_slots if media else None)
        if slot_pool is not None and not slot_pool.acquire(blocking=False):
            if media:
                self.audio_frames_dropped += 1
            return
        send = _send()
        try:
            future = asyncio.run_coroutine_threadsafe(send, loop)
        except RuntimeError:
            send.close()
            if slot_pool is not None:
                slot_pool.release()
            return
        if slot_pool is not None:
            future.add_done_callback(lambda _: slot_pool.release())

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
