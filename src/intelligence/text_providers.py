"""Multi-provider TEXT brain: one OpenAI-compatible chat route, many APIs.

Scope boundary (read this before extending): this module is only for the
non-voice / text agent. Voice is Gemini Live (``src/voice/gemini_live.py``)
and stays Gemini-only — no provider choice here can change the voice model,
and nothing in this module touches the live session.

Every preset below is the same wire format — ``POST {base_url}/chat/completions``
with a Bearer key and OpenAI-style ``tools``/``tool_calls`` — so Gemini
(Google's OpenAI-compatible endpoint), OpenAI, OpenRouter, Inception/Mercury
and any custom OpenAI-compatible server (local Ollama/LM Studio/vLLM, a
gateway, ...) all run through the identical tool loop. Anthropic deliberately
has NO preset: its native API is not OpenAI-shaped, and a preset that only
half-works (text yes, tool calls no) would be a false promise. Claude models
are reachable through OpenRouter (or a custom gateway) instead.

Keys are read from settings (DPAPI-sealed at rest, masked in the dashboard)
or ``.env``/environment, exactly like the existing keys. A key is only ever
sent to its own provider's base URL and is never logged or included in an
error message.
"""

import json
import random
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Tuple


def _normalize_schema(schema: Dict[str, Any]) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    for k, v in schema.items():
        if k == "type" and isinstance(v, str):
            out[k] = v.lower()
        elif isinstance(v, dict):
            out[k] = _normalize_schema(v)
        elif isinstance(v, list):
            out[k] = [_normalize_schema(i) if isinstance(i, dict) else i for i in v]
        else:
            out[k] = v
    if out.get("type") == "object" and "properties" not in out:
        out["properties"] = {}
    return out


def convert_pc_tools_to_openai(
    declarations: Optional[List[Dict[str, Any]]] = None,
) -> List[Dict[str, Any]]:
    """Rose PC tool declarations -> OpenAI function-tool format.

    The declarations import is lazy: pc_controller pulls Windows/desktop
    dependencies, and this module (presets, routing, test-connection)
    must stay importable and testable without them.
    """
    if declarations is None:
        from src.automation.pc_controller import PC_TOOL_DECLARATIONS

        declarations = PC_TOOL_DECLARATIONS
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
        for d in declarations
    ]

# Provider ids that run through this generic tool loop. ``opencode`` /
# ``opencode_cli`` / ``codex_cli`` keep their existing routes (orchestrator
# subtask / local CLI logins) and are intentionally not listed here.
TEXT_PROVIDER_IDS = ("mercury", "gemini", "openai", "openrouter", "custom")

# Old setting values that mean one of the ids above.
_PROVIDER_ALIASES = {
    "inception": "mercury",
    "gemini_flash": "gemini",
    "google": "gemini",
}

# HTTP statuses where retrying the same request cannot succeed.
_FATAL_HTTP_STATUSES = frozenset({400, 401, 403, 404, 405, 422})


def normalize_text_provider(value: Any) -> str:
    """Canonical text-provider id for a settings value, or "" if the value
    names a non-generic route (CLI agents, local heuristic, ...)."""
    raw = str(value or "").strip().lower()
    raw = _PROVIDER_ALIASES.get(raw, raw)
    return raw if raw in TEXT_PROVIDER_IDS else ""


@dataclass(frozen=True)
class TextProviderPreset:
    id: str
    label: str
    base_url: str  # "" for custom: comes from settings
    default_model: str
    key_field: str  # PcSettings attribute holding the API key
    model_field: str  # PcSettings attribute holding the chosen model
    env_key: str  # .env / environment variable for the key
    key_hint: str  # where the user gets a key (shown in Settings)
    extra_headers: Tuple[Tuple[str, str], ...] = ()
    # Only Mercury accepts (and uses) reasoning_effort on this route; other
    # providers may reject unknown fields, so it is sent nowhere else.
    send_reasoning_effort: bool = False
    # Name used inside the system prompt ("Rose (Mercury Non-Voice...)").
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
        send_reasoning_effort=True,
        prompt_name="Mercury",
    ),
    "gemini": TextProviderPreset(
        id="gemini",
        label="Gemini (text)",
        # Google's OpenAI-compatible endpoint; same GEMINI_API_KEY as voice,
        # but this is a text model — voice stays on Gemini Live.
        base_url="https://generativelanguage.googleapis.com/v1beta/openai",
        default_model="gemini-2.5-flash",
        key_field="api_key",
        model_field="gemini_text_model",
        env_key="GEMINI_API_KEY",
        key_hint="aistudio.google.com (same key as voice)",
    ),
    "openai": TextProviderPreset(
        id="openai",
        label="OpenAI",
        base_url="https://api.openai.com/v1",
        default_model="gpt-5-mini",
        key_field="openai_api_key",
        model_field="openai_model",
        env_key="OPENAI_API_KEY",
        key_hint="platform.openai.com",
    ),
    "openrouter": TextProviderPreset(
        id="openrouter",
        label="OpenRouter",
        base_url="https://openrouter.ai/api/v1",
        default_model="openai/gpt-5-mini",
        key_field="openrouter_api_key",
        model_field="openrouter_model",
        env_key="OPENROUTER_API_KEY",
        key_hint="openrouter.ai (Claude/GPT/Gemini/DeepSeek models, one key)",
        extra_headers=(("X-Title", "Rose"),),
    ),
    "custom": TextProviderPreset(
        id="custom",
        label="Custom (OpenAI-compatible)",
        base_url="",
        default_model="",
        key_field="custom_provider_api_key",
        model_field="custom_provider_model",
        env_key="ROSE_CUSTOM_PROVIDER_API_KEY",
        key_hint="any OpenAI-compatible server: Ollama, LM Studio, vLLM, a gateway",
    ),
}


@dataclass
class ResolvedTextProvider:
    """A preset plus the user's actual key/model/base URL, ready to call."""

    preset: TextProviderPreset
    api_key: str = field(default="", repr=False)
    model: str = ""
    base_url: str = ""

    @property
    def id(self) -> str:
        return self.preset.id

    @property
    def label(self) -> str:
        return self.preset.label

    @property
    def chat_url(self) -> str:
        return self.base_url.rstrip("/") + "/chat/completions"

    def missing(self) -> str:
        """Why this provider cannot be called yet, or "" if it can."""
        if not self.base_url.strip():
            return f"{self.label}: no base URL set (Settings → Model & API)."
        if not self.model.strip():
            return f"{self.label}: no model set (Settings → Model & API)."
        # A custom local server (Ollama/LM Studio) often needs no key, so
        # only the hosted presets require one.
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
    if pid == "custom":
        base_url = str(getattr(settings, "custom_provider_base_url", "") or "").strip()
    model = str(getattr(settings, preset.model_field, "") or "").strip() or preset.default_model
    api_key = str(getattr(settings, preset.key_field, "") or "").strip()
    return ResolvedTextProvider(preset=preset, api_key=api_key, model=model, base_url=base_url)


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
        elif isinstance(err, str):
            detail = err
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
        f"7. SELF-UPDATE: When asked to update yourself, call `self_update(action=\"check\")` first; if an update exists, say what is coming and that you will restart, then `self_update(action=\"update\")` — it pulls, reinstalls deps if needed, and restarts automatically. Never ask the user to git pull manually.\n"
        f"8. VISION CLICK: You can SEE the screen via `vision_click` — it screenshots, locates the described element visually, clicks, and verifies. Use it for icons/images/unlabelled controls or when `click_element`/`click_screen_text` cannot find the target; describe it visually ('the settings gear icon top-right'). Never guess coordinates yourself. Text-labelled targets still go through `click_element`/`click_screen_text` first.{mem_block}"
    )


class OpenAICompatTextClient:
    """The generic text-agent tool loop for every preset above.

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

    # -- one HTTP round trip, with the same retry policy Mercury had --
    def _post_chat(
        self,
        provider: ResolvedTextProvider,
        body_obj: Dict[str, Any],
        cancelled: Callable[[], bool],
        max_attempts: int = 3,
        timeout: float = 60.0,
    ) -> Dict[str, Any]:
        body = json.dumps(body_obj).encode("utf-8")
        headers = {"Content-Type": "application/json"}
        if provider.api_key:
            headers["Authorization"] = f"Bearer {provider.api_key}"
        for name, value in provider.preset.extra_headers:
            headers[name] = value
        last_exc: Optional[BaseException] = None
        for attempt in range(1, max(1, max_attempts) + 1):
            if cancelled():
                raise InterruptedError("Task stopped")
            req = urllib.request.Request(
                provider.chat_url, data=body, headers=headers, method="POST"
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

    def test_connection(self, provider: ResolvedTextProvider) -> Dict[str, Any]:
        """One real, tiny chat request so Settings can tell the truth.

        Never raises: returns {ok, provider, model, latencyMs, reply} or
        {ok: False, ..., error} with the provider's own reason. No retry —
        a test should answer fast and say what happened.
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
        try:
            data = self._post_chat(
                provider,
                {
                    "model": provider.model,
                    "messages": [
                        {"role": "user", "content": "Reply with exactly one word: OK"}
                    ],
                },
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
        choices = data.get("choices") or []
        reply = ""
        if choices and isinstance(choices[0], dict):
            reply = _message_text((choices[0].get("message") or {}).get("content"))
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

        messages: List[Dict[str, Any]] = [
            {
                "role": "system",
                "content": build_system_prompt(
                    provider.preset.prompt_name or provider.label,
                    language_mode,
                    memory_context,
                ),
            }
        ]
        if prior_history:
            messages.extend(prior_history)
        messages.append({"role": "user", "content": user_prompt.strip()})

        tools = convert_pc_tools_to_openai(declarations)
        tools_ran = False

        for _ in range(max_steps):
            if cancelled():
                raise InterruptedError("Task stopped")
            body_obj: Dict[str, Any] = {
                "model": provider.model,
                "messages": messages,
            }
            if tools:
                body_obj["tools"] = tools
            if provider.preset.send_reasoning_effort:
                body_obj["reasoning_effort"] = (
                    (reasoning_effort or "high").strip() or "high"
                )
            try:
                data = self._post_chat(provider, body_obj, cancelled=cancelled)
            except TextProviderError as e:
                e.tools_ran = tools_ran
                raise

            choices = data.get("choices") or []
            if not choices or not isinstance(choices[0], dict):
                raise TextProviderError(
                    f"Empty choices from {provider.label}", tools_ran=tools_ran
                )
            msg = choices[0].get("message") or {}
            tool_calls = msg.get("tool_calls") or []
            if not tool_calls:
                reply = _message_text(msg.get("content"))
                if not reply:
                    raise TextProviderError(
                        f"{provider.label} returned no final answer",
                        tools_ran=tools_ran,
                    )
                return reply

            messages.append(msg)
            for tc in tool_calls:
                tc_id = str(tc.get("id", "")) if isinstance(tc, dict) else ""
                fn = (tc.get("function") or {}) if isinstance(tc, dict) else {}
                name = str(fn.get("name", ""))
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

                result = on_tool_call(name, args)
                tools_ran = True
                clean_res = {k: v for k, v in result.items() if k != "base64"}
                encoded = json.dumps(clean_res)
                if len(encoded) > 12000:
                    encoded = json.dumps(
                        {
                            "ok": clean_res.get("ok"),
                            "truncated": True,
                            "originalLength": len(encoded),
                            "preview": encoded[:11800],
                        }
                    )
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": tc_id,
                        "content": encoded,
                    }
                )

        raise TextProviderError(
            "Task incomplete: step limit reached", tools_ran=tools_ran
        )


__all__ = [
    "TEXT_PROVIDER_IDS",
    "TEXT_PROVIDER_PRESETS",
    "OpenAICompatTextClient",
    "ResolvedTextProvider",
    "TextProviderError",
    "TextProviderPreset",
    "build_system_prompt",
    "convert_pc_tools_to_openai",
    "fallback_candidates",
    "normalize_text_provider",
    "resolve_text_provider",
]
