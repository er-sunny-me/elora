"""Window-scoped Windows UI Automation through the pinned agent-desktop CLI."""
import json
import subprocess
import uuid
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from src.core.paths import AGENT_DESKTOP_EXE

_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


class DesktopProvider:
    def __init__(self):
        self.executable = AGENT_DESKTOP_EXE
        self.session = "rose-" + uuid.uuid4().hex

    def _call(self, *args):
        try:
            proc = subprocess.run(
                [str(self.executable), *args, "--session", self.session],
                capture_output=True, encoding="utf-8", errors="replace", timeout=15,
                creationflags=_NO_WINDOW,
            )
            # strict=False: CLIs may emit literal control chars in UI text.
            return json.loads(proc.stdout or "null", strict=False)
        except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
            return {"ok": False, "error": {"code": type(exc).__name__}}

    def snapshot(self, hwnd, limit=80):
        if not hwnd or not self.executable.is_file():
            return None
        reply = self._call("snapshot", "--window-id", f"w-{hwnd}", "-i", "--compact")
        if not reply.get("ok"):
            return None
        data = reply["data"]
        nodes = [data.get("tree")]
        controls = []
        while nodes and len(controls) < limit:
            node = nodes.pop()
            if not isinstance(node, dict):
                continue
            nodes.extend(reversed(node.get("children") or []))
            ref = node.get("ref_id")
            if ref:
                controls.append({"id": ref, "name": str(node.get("name") or "")[:160],
                                 "type": node.get("role"), "actions": node.get("available_actions", [])})
        return controls

    def click(self, ref):
        reply = self._call("click", ref)
        if not reply.get("ok"):
            error = reply.get("error") or {}
            return {"ok": False, "error": f"Accessibility action failed ({error.get('code', 'unknown')}). Inspect the window again."}
        return {"ok": True, "dispatched": True, "provider": "agent-desktop"}


def _exact_name_matches(controls: List[Dict[str, Any]], name: str) -> List[Dict[str, Any]]:
    wanted = (name or "").strip().casefold()
    return [c for c in controls if str(c.get("name") or "").strip().casefold() == wanted]


def activate_named_control(
    hwnd,
    name: str,
    foreground_getter: Optional[Callable[[], Any]] = None,
    expected: str = "",
    *,
    observe_only: bool = False,
    provider: Optional[DesktopProvider] = None,
) -> Optional[Dict[str, Any]]:
    """Semantically activate the uniquely named control in ``hwnd``.

    Returns ``None`` when accessibility data is unavailable or no control
    carries exactly that name, so callers can fall back to OCR/coordinate
    paths. Duplicate exact names are reported as ambiguous instead of
    guessed. With ``observe_only`` nothing is clicked; the result only
    says whether a uniquely named control is present (``verified`` stays
    False because presence alone does not prove selection state).
    """
    if not hwnd or not (name or "").strip():
        return None
    prov = provider or DesktopProvider()
    controls = prov.snapshot(hwnd)
    if not controls:
        return None
    matches = _exact_name_matches(controls, name)
    if not matches:
        return None
    if len(matches) > 1:
        return {
            "ok": False,
            "ambiguous": True,
            "error": f"{len(matches)} controls are named {name!r}. Choose an exact element ID instead of guessing.",
            "candidates": [{"id": c.get("id"), "name": c.get("name"), "type": c.get("type")} for c in matches],
            "doNotClaimDone": True,
        }
    target = matches[0]
    if observe_only:
        return {"ok": True, "present": True, "verified": False,
                "control": {"id": target.get("id"), "name": target.get("name"), "type": target.get("type")},
                "provider": "agent-desktop"}
    if foreground_getter is not None:
        try:
            if foreground_getter() != hwnd:
                return {"ok": False, "error": "Foreground window changed. Inspect it before clicking.",
                        "doNotClaimDone": True}
        except Exception:
            pass
    res = prov.click(target["id"])
    if not res.get("ok"):
        res.setdefault("doNotClaimDone", True)
        return res
    res["control"] = {"id": target.get("id"), "name": target.get("name"), "type": target.get("type")}
    if expected:
        after = prov.snapshot(hwnd) or []
        verified = bool(_exact_name_matches(after, expected))
        res["verified"] = verified
        res["expectedControlName"] = expected
        if not verified:
            res["ok"] = False
            res["error"] = "Click dispatched but expected control not observed. Inspect before retrying."
            res["doNotClaimDone"] = True
    else:
        res["verified"] = True
    return res
