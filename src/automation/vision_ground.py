"""Vision grounding: look at a screenshot, find the described element.

The text layer (accessibility names + OCR) cannot see icons, images, or
custom-drawn controls. This module is the extra layer X approved on
11 Dec 2026: send the screenshot to a Gemini vision model, get back the
element's centre in normalized 0-1000 coordinates, and let the caller
click there. Text stays the first choice; vision is the fallback that
actually sees the screen.
"""

from __future__ import annotations

import json
import re
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Dict, Optional

_MODEL = "gemini-2.5-flash"
_ENDPOINT = (
    "https://generativelanguage.googleapis.com/v1beta/models/"
    f"{_MODEL}:generateContent"
)

_PROMPT = """You are looking at a screenshot of a Windows PC screen.
Find this element: {description}

Reply with ONLY a JSON object, no other text:
{{"found": true, "x": <0-1000>, "y": <0-1000>, "confidence": <0.0-1.0>, "what": "<short name of what you found>"}}
x and y are the element's CENTRE in a 0-1000 coordinate space
(0,0 = top-left corner, 1000,1000 = bottom-right corner).
If the element is not visible, reply:
{{"found": false, "confidence": 0.0, "what": "<what is on screen instead, briefly>"}}
Never guess a location for something you cannot see."""


def _parse_reply(text: str) -> Optional[Dict[str, Any]]:
    """Extract the JSON object from the model reply, tolerating fences."""
    if not text:
        return None
    match = re.search(r"\{.*\}", text, re.DOTALL)
    if not match:
        return None
    try:
        data = json.loads(match.group(0))
    except (json.JSONDecodeError, ValueError):
        return None
    if not isinstance(data, dict) or "found" not in data:
        return None
    return data


def locate(
    screenshot_b64: str,
    description: str,
    api_key: str,
    timeout: float = 25.0,
) -> Dict[str, Any]:
    """Ground `description` in the screenshot.

    Returns {"ok": True, "found": bool, "x": int, "y": int,
    "confidence": float, "what": str} with x/y in normalized 0-1000
    space, or {"ok": False, "error": ...} when the call itself fails.
    A not-found element is ok=True, found=False — never a guessed click.
    """
    if not api_key:
        return {"ok": False, "error": "No Gemini API key configured for vision."}
    if not screenshot_b64:
        return {"ok": False, "error": "No screenshot captured."}
    description = str(description or "").strip()
    if not description:
        return {"ok": False, "error": "Describe the element to find."}

    payload = json.dumps(
        {
            "contents": [
                {
                    "role": "user",
                    "parts": [
                        {"text": _PROMPT.format(description=description)},
                        {
                            "inline_data": {
                                "mime_type": "image/jpeg",
                                "data": screenshot_b64,
                            }
                        },
                    ],
                }
            ],
            "generationConfig": {"temperature": 0.0, "maxOutputTokens": 200},
        }
    ).encode("utf-8")
    url = f"{_ENDPOINT}?key={urllib.parse.quote(api_key)}"
    req = urllib.request.Request(
        url, data=payload, headers={"Content-Type": "application/json"}, method="POST"
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        return {"ok": False, "error": f"Vision model HTTP {e.code}."}
    except (urllib.error.URLError, TimeoutError) as e:
        return {"ok": False, "error": f"Vision model unreachable: {e}"}
    except (json.JSONDecodeError, UnicodeDecodeError) as e:
        return {"ok": False, "error": f"Vision model unreadable reply: {e}"}

    cands = data.get("candidates") or []
    text = ""
    if cands:
        parts = cands[0].get("content", {}).get("parts") or []
        text = "".join(str(p.get("text", "")) for p in parts).strip()
    parsed = _parse_reply(text)
    if parsed is None:
        return {"ok": False, "error": "Vision model did not return a location."}

    if not parsed.get("found"):
        return {
            "ok": True,
            "found": False,
            "confidence": 0.0,
            "what": str(parsed.get("what") or "")[:200],
        }
    try:
        x = int(round(float(parsed["x"])))
        y = int(round(float(parsed["y"])))
        confidence = float(parsed.get("confidence", 0.0))
    except (KeyError, TypeError, ValueError):
        return {"ok": False, "error": "Vision model returned bad coordinates."}
    if not (0 <= x <= 1000 and 0 <= y <= 1000):
        return {"ok": False, "error": "Vision coordinates out of range."}
    return {
        "ok": True,
        "found": True,
        "x": x,
        "y": y,
        "confidence": max(0.0, min(1.0, confidence)),
        "what": str(parsed.get("what") or description)[:200],
    }
