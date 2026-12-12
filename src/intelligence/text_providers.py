"""Multi-provider TEXT brain: presets + a Custom provider, three wire formats.

Scope boundary: this module is only for the non-voice / text agent.
Voice defaults to Gemini Live (``src/voice/gemini_live.py``); the only
other voice option is OpenAI Realtime (testing phase,
``src/voice/openai_realtime.py``) and no text-provider choice touches
either voice session.

X's final preset list (12 Dec 2026) — exactly five new presets plus the
existing Mercury default and one Custom card:

- Google Gemini (AI Studio key, Google's OpenAI-compatible endpoint)
- NVIDIA NIM (``integrate.api.nvidia.com``, OpenAI-compatible)
- OpenRouter (OpenAI-compatible, ``:free`` models)
- Cloudflare Workers AI (OpenAI-compatible, account-scoped URL)
- Z.ai (OpenAI-compatible, free GLM Flash models)
- Custom: user-supplied base URL + key + model, in one of three API
  formats — OpenAI (``/chat/completions``, Bearer), Anthropic
  (``/v1/messages``, ``x-api-key`` + ``anthropic-version``, system prompt
  as its own field) or Gemini (``:generateContent``, ``x-goog-api-key``
  header — Google's current documented auth for the native endpoint;
  Bearer is rejected there).

Tool calling is mapped in all three formats (OpenAI ``tools`` /
Anthropic ``tool_use``+``tool_result`` / Gemini ``functionDeclarations``
+ ``functionResponse``). Whether a given *model* actually calls tools
is the model's business — a model without tool support answers
text-only or errors, and Settings says so instead of pretending.

Keys are read from settings (DPAPI-sealed at rest, masked in the
dashboard) or ``.env``/environment, exactly like the existing keys. A
key is only ever sent to its own provider's base URL and is never
logged or included in an error message.
"""

import json
import random
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Tuple


def _normalize_schema(schema: Dict[str, Any], upper_types: bool = False) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    for k, v in schema.items():
        if k == "additionalProperties" and upper_types:
            continue  # Gemini's schema subset rejects it
        if k == "type" and isinstance(v, str):
            out[k] = v.upper() if upper_types else v.lower()
        elif isinstance(v, dict):
            out[k] = _normalize_schema(v, upper_types)
        elif isinstance(v, list):
            out[k] = [
                _normalize_schema(i, upper_types) if isinstance(i, dict) else i
                for i in v
            ]
        else:
            out[k] = v
    if str(out.get("type", "")).lower() == "object" and "properties" not in out:
        out["properties"] = {}
    return out


def _declarations(
    declarations: Optional[List[Dict[str, Any]]],
) -> List[Dict[str, Any]]:
    """Rose PC tool declarations; lazy import (pc_controller pulls
    Windows/desktop deps, this module must stay importable without)."""
    if declarations is None:
        from src.automation.pc_controller import PC_TOOL_DECLARATIONS

        declarations = PC_TOOL_DECLARATIONS
    return declarations


def convert_pc_tools_to_openai(
    declarations: Optional[List[Dict[str, Any]]] = None,
) -> List[Dict[str, Any]]:
    return [
        {
            "type": "function",
            "function": {
                "name": d["name"],
                "description": d.get("description", ""),
                "parameters": _normalize_schema(
                    d.get("parameters", {"type": "object", "properties": {}})
                ),
            },
        }
        for d in _declarations(declarations)
    ]


def convert_pc_tools_to_anthropic(
    declarations: Optional[List[Dict[str, Any]]] = None,
) -> List[Dict[str, Any]]:
    return [
        {
            "name": d["name"],
            "description": d.get("description", ""),
            "input_schema": _normalize_schema(
                d.get("parameters", {"type": "object", "properties": {}})
            ),
        }
        for d in _declarations(declarations)
    ]


def convert_pc_tools_to_gemini(
    declarations: Optional[List[Dict[str, Any]]] = None,
) -> List[Dict[str, Any]]:
    decls = [
        {
            "name": d["name"],
            "description": d.get("description", ""),
            "parameters": _normalize_schema(
                d.get("parameters", {"type": "object", "properties": {}}),
                upper_types=True,
            ),
        }
        for d in _declarations(declarations)
    ]
    return [{"functionDeclarations": decls}] if decls else []


# Provider ids that run through this module. ``opencode`` /
# ``opencode_cli`` / ``codex_cli`` keep their existing routes and are
# intentionally not listed. "openai" is deliberately NOT a text preset
# (X's final list); an old settings value of "openai" normalizes to ""
# and the caller falls back to the Mercury default, never a dead route.
TEXT_PROVIDER_IDS = (
    "mercury",
    "gemini",
    "nvidia",
    "openrouter",
    "cloudflare",
    "zai",
    "custom",
)

_PROVIDER_ALIASES = {
    "inception": "mercury",
    "gemini_flash": "gemini",
    "google": "gemini",
    "nvidia_nim": "nvidia",
    "nim": "nvidia",
    "cloudflare_workers_ai": "cloudflare",
    "workers_ai": "cloudflare",
    "z_ai": "zai",
    "z.ai": "zai",
    "glm": "zai",
}

CUSTOM_FORMATS = ("openai", "anthropic", "gemini")

# HTTP statuses where retrying the same request cannot succeed.
_FATAL_HTTP_STATUSES = frozenset({400, 401, 403, 404, 405, 422})


def normalize_text_provider(value: Any) -> str:
    """Canonical text-provider id for a settings value, or "" if the value
    names a non-generic route (CLI agents, local heuristic, ...)."""
    raw = str(value or "").strip().lower()
    raw = _PROVIDER_ALIASES.get(raw, raw)
    return raw if raw in TEXT_PROVIDER_IDS else ""


def normalize_custom_format(value: Any) -> str:
    raw = str(value or "").strip().lower()
    return raw if raw in CUSTOM_FORMATS else "openai"


def validate_base_url(url: str, api_format: str = "openai") -> str:
    """Clear, user-facing error for a bad Custom base URL, or "" if OK."""
    clean = (url or "").strip()
    if not clean:
        return "Custom provider: no base URL set (Settings → Model & API)."
    if any(ch.isspace() for ch in clean):
        return f"Custom provider: base URL contains spaces — check it: {clean!r}"
    parsed = urllib.parse.urlparse(clean)
    if parsed.scheme not in ("http", "https"):
        return (
            "Custom provider: base URL must start with http:// or https:// "
            f"(got {clean!r})."
        )
    if not parsed.netloc:
        return f"Custom provider: base URL has no host — check it: {clean!r}"
    if parsed.query or parsed.fragment:
        return (
            "Custom provider: base URL must not contain a query string or "
            f"fragment (got {clean!r}); the API key goes in the key field."
        )
    return ""


@dataclass(frozen=True)
class TextProviderPreset:
    id: str
    label: str
    base_url: str  # "" for custom/cloudflare: built from settings
    default_model: str
    key_field: str  # PcSettings attribute holding the API key
    model_field: str  # PcSettings attribute holding the chosen model
    env_key: str  # .env / environment variable for the key
    key_hint: str  # where the user gets a key (shown in Settings)
    key_url: str = ""  # clickable key link in Settings
    free_limit: str = ""  # one honest free-tier line in Settings
    suggested_models: Tuple[str, ...] = ()
    extra_headers: Tuple[Tuple[str, str], ...] = ()
    # Only Mercury accepts (and uses) reasoning_effort on this route.
    send_reasoning_effort: bool = False
    prompt_name: str = ""


TEXT_PROVIDER_PRESETS: Dict[str, TextProviderPreset] = {
    "mercury": TextProviderPreset(
        id="mercury",
        label="Inception Mercury",
        base_url="https://api.inceptionlabs.ai/v1",
        default_model="mercury-3",
        key_field="inception_api_key",
        model_field="inception_model_id",
        env_key="INCEPTION_API_KEY",
        key_hint="inceptionlabs.ai",
        free_limit="Existing default. If a chosen provider fails, Rose falls back here first.",
        send_reasoning_effort=True,
        prompt_name="Mercury",
    ),
    "gemini": TextProviderPreset(
        id="gemini",
        label="Google Gemini",
        # Google's OpenAI-compatible endpoint; same GEMINI_API_KEY as
        # voice, but this is a text model — voice stays Gemini Live.
        base_url="https://generativelanguage.googleapis.com/v1beta/openai",
        default_model="gemini-2.5-flash",
        key_field="api_key",
        model_field="gemini_text_model",
        env_key="GEMINI_API_KEY",
        key_hint="Google AI Studio (same key as voice)",
        key_url="https://aistudio.google.com/apikey",
        free_limit=(
            "Free tier (AI Studio): Flash-Lite ~500 requests/day, "
            "Gemma 4 ~14,400/day, main Flash only ~20/day."
        ),
        suggested_models=("gemini-2.5-flash-lite", "gemini-2.5-flash"),
    ),
    "nvidia": TextProviderPreset(
        id="nvidia",
        label="NVIDIA NIM",
        base_url="https://integrate.api.nvidia.com/v1",
        default_model="z-ai/glm-5.3-flash",
        key_field="nvidia_api_key",
        model_field="nvidia_model",
        env_key="NVIDIA_API_KEY",
        key_hint="build.nvidia.com (free Developer Program key, nvapi-...)",
        key_url="https://build.nvidia.com",
        free_limit=(
            "Free tier: ~40 requests/minute, no published daily cap. "
            "Honest note: speed can be slow at times."
        ),
        suggested_models=(
            "z-ai/glm-5.3-flash",
            "nvidia/nemotron-3-ultra-550b-a55b",
            "moonshotai/kimi-k3.1-pro",
            "deepseek-ai/deepseek-v4.1-flash",
        ),
    ),
    "openrouter": TextProviderPreset(
        id="openrouter",
        label="OpenRouter",
        base_url="https://openrouter.ai/api/v1",
        default_model="deepseek/deepseek-chat-v3-0324:free",
        key_field="openrouter_api_key",
        model_field="openrouter_model",
        env_key="OPENROUTER_API_KEY",
        key_hint="openrouter.ai — one key, many models; pick a :free model for the free tier",
        key_url="https://openrouter.ai/keys",
        free_limit=(
            "Free tier: :free models 50 requests/day "
            "(1,000/day after a one-time $10 credit purchase)."
        ),
        suggested_models=(
            "deepseek/deepseek-chat-v3-0324:free",
            "qwen/qwen3-coder:free",
        ),
        extra_headers=(("X-Title", "Rose"),),
    ),
    "cloudflare": TextProviderPreset(
        id="cloudflare",
        label="Cloudflare Workers AI",
        base_url="",  # https://api.cloudflare.com/client/v4/accounts/{account_id}/ai/v1
        default_model="@cf/meta/llama-3.1-8b-instruct",
        key_field="cloudflare_api_key",
        model_field="cloudflare_model",
        env_key="CLOUDFLARE_API_TOKEN",
        key_hint="dash.cloudflare.com — API token with Workers AI permission + your Account ID",
        key_url="https://dash.cloudflare.com",
        free_limit="Free tier: 10,000 Neurons/day. Needs your own Account ID in the URL (field below).",
        suggested_models=(
            "@cf/meta/llama-3.1-8b-instruct",
            "@cf/qwen/qwen2.5-coder-32b-instruct",
            "@cf/mistralai/mistral-small-3.1-24b-instruct",
        ),
    ),
    "zai": TextProviderPreset(
        id="zai",
        label="Z.ai",
        base_url="https://api.z.ai/api/paas/v4",
        default_model="glm-4.7-flash",
        key_field="zai_api_key",
        model_field="zai_model",
        env_key="ZAI_API_KEY",
        key_hint="z.ai — free GLM Flash models, no card needed",
        key_url="https://z.ai",
        free_limit=(
            "Free: GLM-4.7-Flash / 4.5-Flash / 4.6V-Flash, no card needed. "
            "Concurrency 1-2 requests; long context (8K+) may be throttled."
        ),
        suggested_models=("glm-4.7-flash", "glm-4.5-flash", "glm-4.6v-flash"),
    ),
    "custom": TextProviderPreset(
        id="custom",
        label="Custom provider",
        base_url="",
        default_model="",
        key_field="custom_provider_api_key",
        model_field="custom_provider_model",
        env_key="ROSE_CUSTOM_PROVIDER_API_KEY",
        key_hint="Your own server/gateway: pick the API format it speaks",
        free_limit=(
            "Your own endpoint — limits are whatever that server gives. "
            "Tool calling works in all three formats if the model supports it."
        ),
    ),
}


@dataclass
class ResolvedTextProvider:
    """A preset plus the user's actual key/model/base URL, ready to call."""

    preset: TextProviderPreset
    api_key: str = ""
    model: str = ""
    base_url: str = ""
    api_format: str = "openai"  # openai | anthropic | gemini (Custom only varies)
    account_id: str = ""  # Cloudflare only; not a secret

    @property
    def id(self) -> str:
        return self.preset.id

    @property
    def label(self) -> str:
        return self.preset.label

    @property
    def chat_url(self) -> str:
        return self.base_url.rstrip("/") + "/chat/completions"

    @property
    def request_url(self) -> str:
        """The exact POST URL for this provider's wire format."""
        base = self.base_url.rstrip("/")
        if self.api_format == "anthropic":
            if base.endswith("/v1/messages"):
                return base
            if base.endswith("/v1"):
                return base + "/messages"
            return base + "/v1/messages"
        if self.api_format == "gemini":
            model = urllib.parse.quote(self.model.strip(), safe="")
            if ":generateContent" in base:
                return base
            if base.endswith("/models"):
                return f"{base}/{model}:generateContent"
            if "/v1beta" in base or base.endswith("/v1"):
                return f"{base}/models/{model}:generateContent"
            return f"{base}/v1beta/models/{model}:generateContent"
        # OpenAI format: accept a base that already ends in the full path.
        if base.endswith("/chat/completions"):
            return base
        return base + "/chat/completions"

    def missing(self) -> str:
        """Why this provider cannot be called yet, or "" if it can."""
        if self.id == "cloudflare" and not self.account_id.strip():
            return (
                "Cloudflare Workers AI: no Account ID set — add it in "
                "Settings → Model & API (dash.cloudflare.com shows it; "
                "the API URL is built from it)."
            )
        if self.id == "custom":
            url_error = validate_base_url(self.base_url, self.api_format)
            if url_error:
                return url_error
        elif not self.base_url.strip():
            return f"{self.label}: no base URL set (Settings → Model & API)."
        if not self.model.strip():
            return f"{self.label}: no model set (Settings → Model & API)."
        # A custom local server (Ollama/LM Studio/a local gateway) often
        # needs no key in any format, so only hosted presets require one.
        if self.id != "custom" and not self.api_key.strip():
            return (
                f"{self.label}: no API key — add it in Settings → Model & API "
                f"or set {self.preset.env_key} in .env."
            )
        return ""

    def public_status(self) -> Dict[str, Any]:
        """Dashboard-safe view: never contains the key itself."""
        return {
            "id": self.id,
            "label": self.label,
            "baseUrl": self.base_url,
            "model": self.model,
            "defaultModel": self.preset.default_model,
            "hasKey": bool(self.api_key.strip()),
            "envKey": self.preset.env_key,
            "keyHint": self.preset.key_hint,
            "keyUrl": self.preset.key_url,
            "freeLimit": self.preset.free_limit,
            "suggestedModels": list(self.preset.suggested_models),
            "format": self.api_format,
            "accountId": self.account_id,
            "ready": not self.missing(),
            "missing": self.missing(),
        }


def resolve_text_provider(settings: Any, provider_id: str) -> Optional[ResolvedTextProvider]:
    """Build the callable config for ``provider_id`` from PcSettings.

    Returns None for ids outside the generic route. Missing key/model/base
    URL does not raise — check ``.missing()`` so the caller can say exactly
    what is absent instead of failing mid-request.
    """
    pid = normalize_text_provider(provider_id)
    if not pid:
        return None
    preset = TEXT_PROVIDER_PRESETS[pid]
    base_url = preset.base_url
    api_format = "openai"
    account_id = ""
    if pid == "custom":
        base_url = str(getattr(settings, "custom_provider_base_url", "") or "").strip()
        api_format = normalize_custom_format(
            getattr(settings, "custom_provider_format", "openai")
        )
    elif pid == "cloudflare":
        account_id = str(
            getattr(settings, "cloudflare_account_id", "") or ""
        ).strip()
        if account_id:
            base_url = (
                "https://api.cloudflare.com/client/v4/accounts/"
                f"{urllib.parse.quote(account_id, safe='')}/ai/v1"
            )
    model = str(getattr(settings, preset.model_field, "") or "").strip() or preset.default_model
    api_key = str(getattr(settings, preset.key_field, "") or "").strip()
    return ResolvedTextProvider(
        preset=preset,
        api_key=api_key,
        model=model,
        base_url=base_url,
        api_format=api_format,
        account_id=account_id,
    )


def fallback_candidates(settings: Any, chosen_id: str) -> List[ResolvedTextProvider]:
    """The old defaults to fall back to when the chosen provider fails:
    Mercury first, then Gemini text — whichever is configured and is not
    the provider that just failed. Empty when nothing can take over, so
    the caller surfaces the original error honestly."""
    chosen = normalize_text_provider(chosen_id)
    out: List[ResolvedTextProvider] = []
    for pid in ("mercury", "gemini"):
        if pid == chosen:
            continue
        resolved = resolve_text_provider(settings, pid)
        if resolved is not None and not resolved.missing():
            # Mercury fallback still honours the user's Mercury on/off
            # switch; Gemini text has no separate switch (key = opt-in).
            if pid == "mercury" and not bool(
                getattr(settings, "use_inception_for_non_voice", True)
            ):
                continue
            out.append(resolved)
    return out


class TextProviderError(RuntimeError):
    """A provider call failed. ``tools_ran`` records whether any PC tool
    already executed during the task — the caller must not silently
    re-run the whole task on a fallback provider in that case, or
    actions (clicks, sends, file writes) would happen twice."""

    def __init__(self, message: str, *, tools_ran: bool = False):
        super().__init__(message)
        self.tools_ran = tools_ran


def _provider_error_detail(exc: urllib.error.HTTPError, api_key: str) -> str:
    """Short, key-free reason from an HTTP error body, when it has one."""
    try:
        raw = exc.read().decode("utf-8", "replace")
    except Exception:
        return ""
    detail = ""
    try:
        data = json.loads(raw)
        err = data.get("error") if isinstance(data, dict) else None
        if isinstance(err, dict):
            detail = str(err.get("message") or err.get("code") or "")
            # Cloudflare nests: {"errors": [{"code":..,"message":..}]}
            if not detail and isinstance(data.get("errors"), list) and data["errors"]:
                first = data["errors"][0]
                if isinstance(first, dict):
                    detail = str(first.get("message") or "")
        elif isinstance(err, str):
            detail = err
        elif isinstance(data, dict) and isinstance(data.get("errors"), list) and data["errors"]:
            first = data["errors"][0]
            if isinstance(first, dict):
                detail = str(first.get("message") or "")
    except Exception:
        detail = raw.strip()
    detail = " ".join(detail.split())[:200]
    if api_key and api_key in detail:
        detail = detail.replace(api_key, "[key]")
    return detail


def _message_text(content: Any) -> str:
    """Assistant content as text: plain string, or a list of parts
    (some OpenAI-compatible servers return ``[{type:text, text:...}]``)."""
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, dict) and isinstance(item.get("text"), str):
                parts.append(item["text"])
            elif isinstance(item, str):
                parts.append(item)
        return "".join(parts).strip()
    return ""


def build_system_prompt(label: str, language_mode: str, memory_context: str = "") -> str:
    mem_block = (
        f"\n\nLong-Term Memory Context:\n{memory_context.strip()}"
        if memory_context.strip()
        else ""
    )
    return (
        f"You are Rose ({label} Non-Voice & Background Mode), an autonomous Windows PC & research agent.\n"
        f"Execute the task directly with tools. Active language mode: {language_mode}. Mirror the user's exact language and register in EVERY reply (English -> English; Hindi -> Hindi; Hinglish -> Hinglish).\n"
        f"CORE DISCIPLINE:\n"
        f"1. GATHER INFO FIRST: Inspect actual PC/browser state (`get_screen_state`, `browser_tabs`, `list_directory`, `read_file`, `discover_pc_agents`) or `web_search` official docs before mutating anything. Never run unbounded `Get-ChildItem -Recurse` without `-Depth`.\n"
        f"2. PLAN BEFORE EXECUTING, VERIFY EVERY CHANGE, ZERO HALLUCINATION: Never claim 'done', 'configured', or 'installed' unless a tool ran AND returned `ok: true` AND `verified` is not `false` (`doNotClaimDone` is not `true`).\n"
        f"3. SIMPLE & FAST: Act directly without stalling. Use `get_screen_state` (returns OCR `screenText`, elements, and open Chrome tabs) or `browser_snapshot` / `browser_get_text` to read the screen.\n"
        f"4. ON-DEMAND SKILLS: Use `use_skill(slug)` ONLY when entering a domain (`browser-automation`, `windows-desktop-control`, `pc-agents-orchestration`, `vault-memory-cron`, etc.) or rely on matched skill playbooks in context.\n"
        f"5. VERSION/UPDATE QUESTIONS: When asked which version/commit is running or whether an update exists, call `self_update(action=\"version\")` / `action=\"check\"` and answer with the exact commit — never guess.\n"
        f"6. SKILLS/MCP QUESTIONS — EXACT ANSWER, NEVER VAGUE: When asked how many skills you have, to show/list skills, or what MCP servers/templates you have, FIRST call `manage_skills(action=\"list\")` or `manage_mcp_plugins(action=\"list\")` + `manage_mcp_plugins(action=\"templates\")`, then answer with the EXACT count and EVERY name from the tool result. Never say 'several', 'some', or 'and more'.\n"
        f"6. CREATE YOUR OWN SKILLS: Author skills yourself with `manage_skills` — never tell the user to write one manually. When asked to make/save a skill, do it in the same turn (hyphenated slug, trigger description, body with concrete steps + exact tools + gotchas, `allowedTools` set). After a non-trivial repeatable task, save it as a skill on your own and say so in one line. ALWAYS `manage_skills(action=\"list\")` first: update a similar existing skill instead of duplicating. Confirm only when the tool returns `verified: true`.\n"
        f"7. SELF-UPDATE: When asked to update yourself, call `self_update(action=\"check\")` first; if an update exists, say what is coming and that you will restart, then `self_update(action=\"update\")` — it pulls, reinstalls dependencies if needed, and restarts automatically. Never ask the user to git pull manually.\n"
        f"8. VISION CLICK: You can SEE the screen via `vision_click` — it screenshots, locates the described element visually, clicks, and verifies. Use it for icons/images/unlabelled controls or when `click_element`/`click_screen_text` cannot find the target; describe it visually ('the settings gear icon top-right'). Never guess coordinates yourself. Text-labelled targets still go through `click_element`/`click_screen_text` first.{mem_block}"
    )


def _tool_result_text(result: Dict[str, Any]) -> str:
    clean = {k: v for k, v in result.items() if k != "base64"}
    encoded = json.dumps(clean)
    if len(encoded) > 12000:
        encoded = json.dumps(
            {
                "ok": clean.get("ok"),
                "truncated": True,
                "originalLength": len(encoded),
                "preview": encoded[:11800],
            }
        )
    return encoded


class OpenAICompatTextClient:
    """The text-agent tool loop for every preset + Custom, all 3 formats.

    Name kept from the OpenAI-only first build (existing imports/tests);
    it now speaks OpenAI, Anthropic and Gemini native wire formats.
    ``urlopen`` and ``sleep`` are injectable so tests mock HTTP — no real
    key or network in the test suite.
    """

    def __init__(
        self,
        urlopen: Callable[..., Any] = urllib.request.urlopen,
        sleep: Callable[[float], None] = time.sleep,
    ):
        self._urlopen = urlopen
        self._sleep = sleep

    # -- auth headers per format -------------------------------------
    def _headers(self, provider: ResolvedTextProvider) -> Dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if provider.api_key:
            if provider.api_format == "anthropic":
                headers["x-api-key"] = provider.api_key
            elif provider.api_format == "gemini":
                # Google's native endpoint rejects Bearer; documented
                # auth is the x-goog-api-key header (research-verified).
                headers["x-goog-api-key"] = provider.api_key
            else:
                headers["Authorization"] = f"Bearer {provider.api_key}"
        if provider.api_format == "anthropic":
            headers["anthropic-version"] = "2023-06-01"
        for name, value in provider.preset.extra_headers:
            headers[name] = value
        return headers

    # -- one HTTP round trip, with the same retry policy Mercury had --
    def _post(
        self,
        provider: ResolvedTextProvider,
        body_obj: Dict[str, Any],
        cancelled: Callable[[], bool],
        max_attempts: int = 3,
        timeout: float = 60.0,
    ) -> Dict[str, Any]:
        body = json.dumps(body_obj).encode("utf-8")
        headers = self._headers(provider)
        last_exc: Optional[BaseException] = None
        for attempt in range(1, max(1, max_attempts) + 1):
            if cancelled():
                raise InterruptedError("Task stopped")
            req = urllib.request.Request(
                provider.request_url, data=body, headers=headers, method="POST"
            )
            try:
                with self._urlopen(req, timeout=timeout) as resp:
                    return json.loads(resp.read().decode("utf-8"))
            except urllib.error.HTTPError as e:
                last_exc = e
                detail = _provider_error_detail(e, provider.api_key)
                suffix = f": {detail}" if detail else f": {e.reason}"
                if e.code in _FATAL_HTTP_STATUSES:
                    raise TextProviderError(
                        f"{provider.label} API error (HTTP {e.code}){suffix}"
                    ) from e
                if attempt >= max_attempts:
                    raise TextProviderError(
                        f"{provider.label} transient error after {attempt} attempts "
                        f"(HTTP {e.code}){suffix}"
                    ) from e
            except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as e:
                last_exc = e
                if attempt >= max_attempts:
                    raise TextProviderError(
                        f"{provider.label} network/response error after {attempt} "
                        f"attempts: {e}"
                    ) from e
            delay = min(6.0, (0.8 * (2 ** (attempt - 1))) * random.uniform(0.85, 1.15))
            waited = 0.0
            while waited < delay:
                if cancelled():
                    raise InterruptedError("Task stopped")
                step = min(0.2, delay - waited)
                self._sleep(step)
                waited += step
        raise TextProviderError(f"{provider.label} request failed: {last_exc}")

    # Back-compat name (older callers/tests).
    _post_chat = _post

    # -- request/response shaping per format --------------------------
    def _initial_messages(
        self,
        provider: ResolvedTextProvider,
        system_prompt: str,
        prior_history: Optional[List[Dict[str, Any]]],
        user_prompt: str,
    ) -> List[Dict[str, Any]]:
        history = [
            m
            for m in (prior_history or [])
            if isinstance(m, dict)
            and m.get("role") in ("user", "assistant")
            and str(m.get("content") or "").strip()
        ]
        if provider.api_format == "gemini":
            contents = [
                {
                    "role": "model" if m["role"] == "assistant" else "user",
                    "parts": [{"text": str(m["content"])}],
                }
                for m in history
            ]
            contents.append({"role": "user", "parts": [{"text": user_prompt.strip()}]})
            return contents
        messages: List[Dict[str, Any]] = []
        if provider.api_format == "openai":
            messages.append({"role": "system", "content": system_prompt})
        # Anthropic carries the system prompt as its own top-level field.
        messages.extend(
            {"role": m["role"], "content": str(m["content"])} for m in history
        )
        messages.append({"role": "user", "content": user_prompt.strip()})
        return messages

    def _request_body(
        self,
        provider: ResolvedTextProvider,
        system_prompt: str,
        messages: List[Dict[str, Any]],
        declarations: Optional[List[Dict[str, Any]]],
        reasoning_effort: str,
        *,
        tiny: bool = False,
    ) -> Dict[str, Any]:
        if provider.api_format == "anthropic":
            body: Dict[str, Any] = {
                "model": provider.model,
                "max_tokens": 64 if tiny else 4096,
                "system": system_prompt,
                "messages": messages,
            }
            if not tiny:
                tools = convert_pc_tools_to_anthropic(declarations)
                if tools:
                    body["tools"] = tools
            return body
        if provider.api_format == "gemini":
            body = {
                "systemInstruction": {"parts": [{"text": system_prompt}]},
                "contents": messages,
            }
            if tiny:
                body["generationConfig"] = {"maxOutputTokens": 64}
            else:
                tools = convert_pc_tools_to_gemini(declarations)
                if tools:
                    body["tools"] = tools
            return body
        body = {"model": provider.model, "messages": messages}
        if not tiny:
            tools = convert_pc_tools_to_openai(declarations)
            if tools:
                body["tools"] = tools
            if provider.preset.send_reasoning_effort:
                body["reasoning_effort"] = (
                    (reasoning_effort or "high").strip() or "high"
                )
        return body

    def _parse_reply(
        self, provider: ResolvedTextProvider, data: Dict[str, Any]
    ) -> Tuple[str, List[Dict[str, Any]], Optional[Dict[str, Any]]]:
        """(text, tool_calls[{id,name,args}], raw assistant message to append)."""
        if provider.api_format == "anthropic":
            blocks = data.get("content") or []
            text_parts, calls = [], []
            for block in blocks:
                if not isinstance(block, dict):
                    continue
                if block.get("type") == "text":
                    text_parts.append(str(block.get("text") or ""))
                elif block.get("type") == "tool_use":
                    args = block.get("input")
                    calls.append(
                        {
                            "id": str(block.get("id") or ""),
                            "name": str(block.get("name") or ""),
                            "args": args if isinstance(args, dict) else {},
                        }
                    )
            raw = {"role": "assistant", "content": blocks} if blocks else None
            return "".join(text_parts).strip(), calls, raw
        if provider.api_format == "gemini":
            candidates = data.get("candidates") or []
            content = {}
            if candidates and isinstance(candidates[0], dict):
                content = candidates[0].get("content") or {}
            parts = content.get("parts") or []
            text_parts, calls = [], []
            for part in parts:
                if not isinstance(part, dict):
                    continue
                if isinstance(part.get("text"), str):
                    text_parts.append(part["text"])
                fc = part.get("functionCall")
                if isinstance(fc, dict):
                    args = fc.get("args")
                    calls.append(
                        {
                            "id": str(fc.get("id") or fc.get("name") or ""),
                            "name": str(fc.get("name") or ""),
                            "args": args if isinstance(args, dict) else {},
                        }
                    )
            raw = {"role": "model", "parts": parts} if parts else None
            return "".join(text_parts).strip(), calls, raw
        choices = data.get("choices") or []
        if not choices or not isinstance(choices[0], dict):
            return "", [], None
        msg = choices[0].get("message") or {}
        calls = []
        for tc in msg.get("tool_calls") or []:
            if not isinstance(tc, dict):
                continue
            fn = tc.get("function") or {}
            raw_args = fn.get("arguments")
            args: Dict[str, Any] = {}
            if isinstance(raw_args, str) and raw_args.strip():
                try:
                    parsed = json.loads(raw_args)
                    if isinstance(parsed, dict):
                        args = parsed
                except Exception:
                    pass
            elif isinstance(raw_args, dict):
                args = raw_args
            calls.append(
                {
                    "id": str(tc.get("id") or ""),
                    "name": str(fn.get("name") or ""),
                    "args": args,
                }
            )
        return _message_text(msg.get("content")), calls, msg

    def _append_tool_results(
        self,
        provider: ResolvedTextProvider,
        messages: List[Dict[str, Any]],
        results: List[Tuple[Dict[str, Any], str]],
    ) -> None:
        if provider.api_format == "anthropic":
            messages.append(
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "tool_result",
                            "tool_use_id": call["id"],
                            "content": text,
                        }
                        for call, text in results
                    ],
                }
            )
        elif provider.api_format == "gemini":
            messages.append(
                {
                    "role": "user",
                    "parts": [
                        {
                            "functionResponse": {
                                "name": call["name"],
                                "response": {"output": text},
                            }
                        }
                        for call, text in results
                    ],
                }
            )
        else:
            for call, text in results:
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": call["id"],
                        "content": text,
                    }
                )

    def test_connection(self, provider: ResolvedTextProvider) -> Dict[str, Any]:
        """One real, tiny request so Settings can tell the truth.

        Never raises: returns {ok, provider, model, latencyMs, reply} or
        {ok: False, ..., error} with the provider's own reason. No retry —
        a test should answer fast and say what happened. Checks chat only,
        not tool calling (Settings says so).
        """
        missing = provider.missing()
        if missing:
            return {
                "ok": False,
                "provider": provider.id,
                "label": provider.label,
                "model": provider.model,
                "error": missing,
            }
        started = time.monotonic()
        messages = self._initial_messages(
            provider, "You are a connection test.", None,
            "Reply with exactly one word: OK",
        )
        try:
            data = self._post(
                provider,
                self._request_body(
                    provider, "You are a connection test.", messages, [],
                    "high", tiny=True,
                ),
                cancelled=lambda: False,
                max_attempts=1,
                timeout=30.0,
            )
        except Exception as e:  # TextProviderError or anything unexpected
            return {
                "ok": False,
                "provider": provider.id,
                "label": provider.label,
                "model": provider.model,
                "latencyMs": round((time.monotonic() - started) * 1000),
                "error": str(e),
            }
        reply, _calls, _raw = self._parse_reply(provider, data)
        if not reply:
            return {
                "ok": False,
                "provider": provider.id,
                "label": provider.label,
                "model": provider.model,
                "latencyMs": round((time.monotonic() - started) * 1000),
                "error": f"{provider.label} answered but with no text "
                f"(model '{provider.model}' may not be a chat model).",
            }
        return {
            "ok": True,
            "provider": provider.id,
            "label": provider.label,
            "model": provider.model,
            "latencyMs": round((time.monotonic() - started) * 1000),
            "reply": reply[:80],
        }

    def run_task(
        self,
        provider: ResolvedTextProvider,
        language_mode: str,
        user_prompt: str,
        on_tool_call: Callable[[str, Dict[str, Any]], Dict[str, Any]],
        memory_context: str = "",
        prior_history: Optional[List[Dict[str, Any]]] = None,
        max_steps: int = 22,
        reasoning_effort: str = "high",
        cancelled: Callable[[], bool] = lambda: False,
        declarations: Optional[List[Dict[str, Any]]] = None,
    ) -> str:
        missing = provider.missing()
        if missing:
            raise TextProviderError(missing)

        system_prompt = build_system_prompt(
            provider.preset.prompt_name or provider.label,
            language_mode,
            memory_context,
        )
        messages = self._initial_messages(
            provider, system_prompt, prior_history, user_prompt
        )
        tools_ran = False

        for _ in range(max_steps):
            if cancelled():
                raise InterruptedError("Task stopped")
            body_obj = self._request_body(
                provider, system_prompt, messages, declarations, reasoning_effort
            )
            try:
                data = self._post(provider, body_obj, cancelled=cancelled)
            except TextProviderError as e:
                e.tools_ran = tools_ran
                raise

            reply, calls, raw_assistant = self._parse_reply(provider, data)
            if not calls:
                if not reply:
                    raise TextProviderError(
                        f"{provider.label} returned no final answer",
                        tools_ran=tools_ran,
                    )
                return reply

            if raw_assistant is not None:
                messages.append(raw_assistant)
            results: List[Tuple[Dict[str, Any], str]] = []
            for call in calls:
                result = on_tool_call(call["name"], call["args"])
                tools_ran = True
                results.append((call, _tool_result_text(result)))
            self._append_tool_results(provider, messages, results)

        raise TextProviderError(
            "Task incomplete: step limit reached", tools_ran=tools_ran
        )


# Clearer name for new code; the old name stays for existing imports.
TextProviderClient = OpenAICompatTextClient

__all__ = [
    "CUSTOM_FORMATS",
    "TEXT_PROVIDER_IDS",
    "TEXT_PROVIDER_PRESETS",
    "OpenAICompatTextClient",
    "ResolvedTextProvider",
    "TextProviderClient",
    "TextProviderError",
    "TextProviderPreset",
    "build_system_prompt",
    "convert_pc_tools_to_anthropic",
    "convert_pc_tools_to_gemini",
    "convert_pc_tools_to_openai",
    "fallback_candidates",
    "normalize_custom_format",
    "normalize_text_provider",
    "resolve_text_provider",
    "validate_base_url",
]
