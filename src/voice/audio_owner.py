"""Audio-owner selection for the dashboard WS server.

The backend WS server carries more than dashboard tabs: the floating
HUD widget and HUD page connect over the same socket for state /
amplitude, but they have no microphone. Picking an arbitrary client
from the connection set as the voice session's audio owner could
land on the HUD — the real dashboard then never opened its browser
mic (it only does so when it owns audio) and Gemini heard nothing,
while the HUD's reconnects could stop the session outright
(11 Dec 2026, "Gemini sahi se sun nahi raha").

Clients therefore carry a role: "dashboard" (default; a real tab
with a mic) or "hud" (connects with ?client=hud). Only dashboard
clients can own audio. These helpers are pure so they can be unit
tested without the Windows/audio stack.
"""

import urllib.parse
from typing import Any, Dict, Iterable, Optional


def client_role_from_path(path: str) -> str:
    """Role for a WS connection from its request path.

    The HUD connects to /?client=hud; everything else (dashboard
    tabs, older clients) is a dashboard client.
    """
    try:
        query = urllib.parse.parse_qs(urllib.parse.urlparse(path or "").query)
    except Exception:
        return "dashboard"
    if (query.get("client") or [""])[0] == "hud":
        return "hud"
    return "dashboard"


def dashboard_clients(clients: Iterable[Any], roles: Dict[Any, str]) -> list:
    """Connected clients that can own audio (real dashboard tabs)."""
    return [ws for ws in clients if roles.get(ws, "dashboard") == "dashboard"]


def pick_audio_owner(
    clients: Iterable[Any],
    roles: Dict[Any, str],
    client_id: Optional[Any] = None,
):
    """The dashboard tab that owns a session's audio, or None for a
    headless PC-audio start. An explicit client_id must match a
    dashboard tab (a HUD id never matches); otherwise the last
    dashboard tab in iteration order wins. Never returns a HUD
    client."""
    tabs = dashboard_clients(clients, roles)
    if client_id is not None:
        return next((ws for ws in tabs if str(ws.id) == str(client_id)), None)
    return tabs[-1] if tabs else None
