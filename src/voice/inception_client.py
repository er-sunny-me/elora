import json
import random
import time
import urllib.error
import urllib.request
from typing import Any, Callable, Dict, List, Optional

from src.automation.pc_controller import PC_TOOL_DECLARATIONS

INCEPTION_CHAT_URL = "https://api.inceptionlabs.ai/v1/chat/completions"
INCEPTION_MODELS_URL = "https://api.inceptionlabs.ai/v1/models"
DEFAULT_INCEPTION_MODELS = ["mercury-3", "mercury-2.5", "mercury-2"]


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


def convert_pc_tools_to_openai(declarations: Optional[List[Dict[str, Any]]] = None) -> List[Dict[str, Any]]:
    return [
        {
            "type": "function",
            "function": {
                "name": d["name"],
                "description": d.get("description", ""),
                "parameters": _normalize_schema(d.get("parameters", {"type": "object", "properties": {}})),
            },
        }
        for d in (declarations if declarations is not None else PC_TOOL_DECLARATIONS)
    ]


def fetch_inception_models(api_key: str) -> List[str]:
    key = api_key.strip()
    if not key:
        return list(DEFAULT_INCEPTION_MODELS)
    req = urllib.request.Request(
        INCEPTION_MODELS_URL,
        headers={"Authorization": f"Bearer {key}"},
        method="GET",
    )
    with urllib.request.urlopen(req, timeout=12) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    ids = [m["id"] for m in data.get("data", []) if isinstance(m, dict) and m.get("id")]
    return ids if ids else list(DEFAULT_INCEPTION_MODELS)


class InceptionPcClient:
    @staticmethod
    def _urlopen_with_retry(
        req: urllib.request.Request,
        cancelled: Callable[[], bool],
        max_attempts: int = 3,
        timeout: float = 60.0,
    ) -> Dict[str, Any]:
        last_exc: Optional[BaseException] = None
        for attempt in range(1, max(1, max_attempts) + 1):
            if cancelled():
                raise InterruptedError("Task stopped")
            try:
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    return json.loads(resp.read().decode("utf-8"))
            except urllib.error.HTTPError as e:
                last_exc = e
                if e.code in (400, 401, 403, 404, 405, 422):
                    raise RuntimeError(f"Mercury API error (HTTP {e.code}): {e.reason}") from e
                if attempt >= max_attempts:
                    raise RuntimeError(f"Mercury transient error after {attempt} attempts (HTTP {e.code})") from e
            except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as e:
                last_exc = e
                if attempt >= max_attempts:
                    raise RuntimeError(f"Mercury network/response error after {attempt} attempts: {e}") from e
            delay = min(6.0, (0.8 * (2 ** (attempt - 1))) * random.uniform(0.85, 1.15))
            waited = 0.0
            while waited < delay:
                if cancelled():
                    raise InterruptedError("Task stopped")
                step = min(0.2, delay - waited)
                time.sleep(step)
                waited += step
        raise RuntimeError(f"Mercury request failed: {last_exc}")

    def run_task(
        self,
        api_key: str,
        model_id: str,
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
        key = api_key.strip()
        if not key:
            raise ValueError("Inception API Key missing.")

        mem_block = f"\n\nLong-Term Memory Context:\n{memory_context.strip()}" if memory_context.strip() else ""
        sys_prompt = (
            f"You are Rose (Mercury Non-Voice & Background Mode), an autonomous Windows PC & research agent.\n"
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

        messages: List[Dict[str, Any]] = [{"role": "system", "content": sys_prompt}]
        if prior_history:
            messages.extend(prior_history)
        messages.append({"role": "user", "content": user_prompt.strip()})

        tools = convert_pc_tools_to_openai(declarations)
        model = model_id.strip() or "mercury-3"
        effort = (reasoning_effort or "high").strip() or "high"

        for _ in range(max_steps):
            if cancelled():
                raise InterruptedError("Task stopped")
            body = json.dumps(
                {
                    "model": model,
                    "messages": messages,
                    "tools": tools,
                    "reasoning_effort": effort,
                }
            ).encode("utf-8")

            req = urllib.request.Request(
                INCEPTION_CHAT_URL,
                data=body,
                headers={
                    "Content-Type": "application/json",
                    "Authorization": f"Bearer {key}",
                },
                method="POST",
            )
            data = self._urlopen_with_retry(req, cancelled=cancelled)

            choices = data.get("choices", [])
            if not choices:
                raise RuntimeError("Empty choices from Inception Mercury")
            msg = choices[0]["message"]
            tool_calls = msg.get("tool_calls") or []
            if not tool_calls:
                reply = str(msg.get("content") or "").strip()
                if not reply:
                    raise RuntimeError("Mercury returned no final answer")
                return reply

            messages.append(msg)
            for tc in tool_calls:
                tc_id = str(tc.get("id", ""))
                fn = tc.get("function") or {}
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

        raise RuntimeError("Task incomplete: step limit reached")
