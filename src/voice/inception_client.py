"""Inception Mercury text client — now a thin wrapper.

Mercury was the original (and remains the default) non-voice brain. The
tool loop itself lives in ``src/intelligence/text_providers.py`` so every
OpenAI-compatible provider (Gemini text, OpenAI, OpenRouter, custom) runs
the exact same loop; this module keeps the old public names and behaviour
for existing callers and tests. Voice is separate: Gemini Live only
(``src/voice/gemini_live.py``), untouched by provider choice.
"""

import json
import urllib.request
from typing import Any, Callable, Dict, List, Optional

from src.intelligence.text_providers import (
    TEXT_PROVIDER_PRESETS,
    OpenAICompatTextClient,
    ResolvedTextProvider,
    convert_pc_tools_to_openai,
)

__all__ = [
    "DEFAULT_INCEPTION_MODELS",
    "INCEPTION_CHAT_URL",
    "INCEPTION_MODELS_URL",
    "InceptionPcClient",
    "convert_pc_tools_to_openai",
    "fetch_inception_models",
]

INCEPTION_CHAT_URL = "https://api.inceptionlabs.ai/v1/chat/completions"
INCEPTION_MODELS_URL = "https://api.inceptionlabs.ai/v1/models"
DEFAULT_INCEPTION_MODELS = ["mercury-3", "mercury-2.5", "mercury-2"]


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
    """Mercury through the shared OpenAI-compatible tool loop."""

    def __init__(self, client: Optional[OpenAICompatTextClient] = None):
        self._client = client or OpenAICompatTextClient()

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
        preset = TEXT_PROVIDER_PRESETS["mercury"]
        provider = ResolvedTextProvider(
            preset=preset,
            api_key=key,
            model=model_id.strip() or "mercury-3",
            base_url=preset.base_url,
        )
        return self._client.run_task(
            provider,
            language_mode=language_mode,
            user_prompt=user_prompt,
            on_tool_call=on_tool_call,
            memory_context=memory_context,
            prior_history=prior_history,
            max_steps=max_steps,
            reasoning_effort=reasoning_effort,
            cancelled=cancelled,
            declarations=declarations,
        )
