"""Dashboard inventory endpoints (Run 75, NEW MANDATE #6 — OpenClaw
gateway inventory).

OpenClaw exposes its skills/hooks inventory through the Gateway
(``openclaw hooks list`` asks the Gateway for its inventory; skills
are listed the same way). Rose's backend already had ``list_skills()``
(Run 70) and ``list_hooks()`` (Run 71) for Python callers, but no HTTP
route — the dashboard could not see them. This run adds
``GET /api/skills`` and ``GET /api/hooks``; this file tests them over a
real HTTP server on the same fake-``sounddevice`` harness as
tests/test_hooks.py (same setUpModule/tearDownModule eviction pattern,
same env-override block + session-thread join in tearDown so no stray
thread ever runs a real Gemini session).
"""
import json
import os
import sys
import tempfile
import threading
import time
import types
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from unittest.mock import patch

import numpy as np


# ---------------------------------------------------------------------------
# fake sounddevice (copied minimal from tests/test_hooks.py)
# ---------------------------------------------------------------------------


class _FakeInputStream:
    def __init__(self, device=None, samplerate=16000, channels=1,
                 dtype="int16", blocksize=960, callback=None, **kwargs):
        self.callback = callback
        self.started = False
        self.stopped = False
        self.closed = False

    def start(self):
        self.started = True

    def stop(self):
        self.stopped = True

    def close(self):
        self.closed = True

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
        return False

    def read(self, frames):
        return np.zeros((frames, 1), dtype=np.int16), False


class _FakeOutputStream:
    def __init__(self, device=None, samplerate=24000, channels=1,
                 dtype="int16", blocksize=1024, latency="high",
                 callback=None, **kwargs):
        self.callback = callback
        self.started = False
        self.stopped = False
        self.closed = False

    def start(self):
        self.started = True

    def stop(self):
        self.stopped = True

    def close(self):
        self.closed = True

    def drain(self, frames):
        out = np.zeros((frames, 1), dtype=np.int16)
        if self.callback is not None:
            self.callback(out, frames, None, None)
        return out[:, 0].copy()


_FAKE_DEVICES = [
    {"name": "Microphone Array", "hostapi": 0, "default_samplerate": 48000,
     "max_input_channels": 1, "max_output_channels": 0},
    {"name": "Speakers", "hostapi": 0, "default_samplerate": 48000,
     "max_input_channels": 0, "max_output_channels": 2},
]


def _install_fake_sounddevice():
    stub = types.ModuleType("sounddevice")
    stub.query_hostapis = lambda: [
        {"name": "Windows WASAPI", "default_input_device": 0,
         "default_output_device": 1}
    ]
    stub.query_devices = lambda: list(_FAKE_DEVICES)
    stub.InputStream = _FakeInputStream
    stub.OutputStream = _FakeOutputStream
    sys.modules["sounddevice"] = stub
    return stub


def setUpModule():
    for name in ("src.app", "src.voice.audio_engine", "app", "audio_engine"):
        sys.modules.pop(name, None)
    _install_fake_sounddevice()


def tearDownModule():
    for name in ("src.app", "src.voice.audio_engine", "app", "audio_engine", "sounddevice"):
        sys.modules.pop(name, None)


class TestSkillsHooksApi(unittest.TestCase):
    """GET /api/skills and GET /api/hooks serve the live registries."""

    def setUp(self):
        self._env_patch = patch("src.voice.gemini_live.get_env_overrides", return_value={})
        self._env_patch.start()
        self._app_env_patch = patch("src.app.get_env_overrides", return_value={})
        self._app_env_patch.start()
        from src.app import RosePcBackend, make_http_handler

        self.tmp = tempfile.TemporaryDirectory()
        with patch.dict(os.environ, {"ROSE_WORKSPACE_ROOT": self.tmp.name}):
            self.backend = RosePcBackend(http_port=0, ws_port=0)
        self.b = self.backend
        self.b._refresh_env_settings = lambda: None  # keep test api key
        self.b.settings.api_key = "test-key"
        self.b._broadcast = lambda msg: None
        self.b._broadcast_state = lambda: None
        self.b._append_log = lambda who, text, kind="chat": None

        self.httpd = ThreadingHTTPServer(
            ("127.0.0.1", 0), make_http_handler(self.b))
        self.http_port = self.httpd.server_address[1]
        # parse_request() only accepts Host 127.0.0.1:<backend.http_port>.
        self.b.http_port = self.http_port
        self._thread = threading.Thread(
            target=self.httpd.serve_forever, daemon=True)
        self._thread.start()
        time.sleep(0.05)

    def tearDown(self):
        try:
            self.httpd.shutdown()
            self.httpd.server_close()
        except Exception:
            pass
        try:
            self.backend.stop_all()
        except Exception:
            pass
        thread = self.b._session_thread
        if thread is not None:
            thread.join(timeout=5)
        self._env_patch.stop()
        self._app_env_patch.stop()
        self.tmp.cleanup()

    def _get(self, path):
        url = f"http://127.0.0.1:{self.http_port}{path}"
        with urllib.request.urlopen(url, timeout=5) as resp:
            return resp.status, resp.headers.get("Content-Type"), json.loads(resp.read())

    def test_skills_endpoint_lists_bundled_skills(self):
        status, ctype, payload = self._get("/api/skills")
        self.assertEqual(status, 200)
        self.assertIn("application/json", ctype)
        self.assertTrue(payload["ok"], payload)
        names = {s["name"] for s in payload["skills"]}
        self.assertEqual(
            names,
            {
                "research-topic", "compare-two-things", "organise-folder",
                "browser-automation", "pc-agents-orchestration",
                "vault-memory-cron", "windows-desktop-control",
                "youtube-studio-upload", "github-workflow",
                "windows-troubleshoot",
            },
        )
        self.assertIsInstance(payload["errors"], dict)
        self.assertEqual(payload["stats"]["skills"], 10)
        # Every listed skill carries the fields the panel needs.
        for skill in payload["skills"]:
            self.assertIn("description", skill)
            self.assertIn("eligible", skill)
            self.assertIn("userInvocable", skill)

    def test_skills_endpoint_matches_backend_method(self):
        _, _, payload = self._get("/api/skills")
        self.assertEqual(payload, self.b.intelligence.list_skills())

    def test_hooks_endpoint_lists_bundled_hook(self):
        status, _, payload = self._get("/api/hooks")
        self.assertEqual(status, 200)
        self.assertTrue(payload["ok"], payload)
        names = {h["name"] for h in payload["hooks"]}
        self.assertIn("session-logger", names)
        self.assertIsInstance(payload["errors"], dict)
        # Async-dispatch counters (Run 74) are part of the stats.
        for key in ("asyncDispatches", "asyncQueued", "asyncDropped",
                    "asyncTimeouts", "asyncHandlerErrors"):
            self.assertIn(key, payload["stats"])

    def test_hooks_endpoint_matches_backend_method(self):
        _, _, payload = self._get("/api/hooks")
        self.assertEqual(payload, self.b.list_hooks())

    def test_hooks_endpoint_reflects_live_registry_state(self):
        # Register a hook after boot: the endpoint serves the live
        # registry, not a boot-time snapshot.
        self.b.hooks.register(
            "probe-hook", ["wake:detected"],
            lambda event, payload: None)
        _, _, payload = self._get("/api/hooks")
        probe = [h for h in payload["hooks"] if h["name"] == "probe-hook"]
        self.assertEqual(len(probe), 1)
        self.assertTrue(probe[0]["enabled"])
        # Disabling it is visible on the next read, too.
        self.assertTrue(self.b.hooks.disable("probe-hook"))
        _, _, payload = self._get("/api/hooks")
        probe = [h for h in payload["hooks"] if h["name"] == "probe-hook"]
        self.assertFalse(probe[0]["enabled"])

    def test_unknown_api_path_does_not_return_json_success(self):
        # Unknown /api paths fall through to the static handler, which
        # serves the SPA index.html for anything it cannot find — so the
        # caller gets HTML, never a JSON success payload.
        url = f"http://127.0.0.1:{self.http_port}/api/no-such-endpoint"
        with urllib.request.urlopen(url, timeout=5) as resp:
            self.assertEqual(resp.status, 200)
            self.assertIn("text/html", resp.headers.get("Content-Type"))
            body = resp.read()
        self.assertNotIn(b'"ok": true', body)


if __name__ == "__main__":
    unittest.main()
