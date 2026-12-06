"""Window-scoped Windows UI Automation through the pinned agent-desktop CLI."""
import json
import subprocess
import uuid
from pathlib import Path


class DesktopProvider:
    def __init__(self):
        self.executable = Path(__file__).parent / ".tools/agent-desktop/1.4.0/agent-desktop.exe"
        self.session = "rose-" + uuid.uuid4().hex

    def _call(self, *args):
        try:
            proc = subprocess.run(
                [str(self.executable), *args, "--session", self.session],
                capture_output=True, encoding="utf-8", errors="replace", timeout=15,
                creationflags=subprocess.CREATE_NO_WINDOW,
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
