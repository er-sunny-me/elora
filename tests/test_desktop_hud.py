import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.integrations.desktop_hud import DesktopHudController, RosePuppetRenderer, build_desktop_hud_html


class TestDesktopHud(unittest.TestCase):
    def test_hud_html_embeds_2d_avatar_and_ports(self):
        html = build_desktop_hud_html(http_port=8765, ws_port=8766)
        self.assertIn("/avatar-2d/Rose.html?transparent=1", html)
        self.assertIn("ws://127.0.0.1:8766", html)
        self.assertIn("roseAvatar", html)
        self.assertIn("bottom-dock", html)
        self.assertIn("model-stage", html)
        self.assertIn("/api/chat", html)

    def test_native_puppet_renderer_produces_transparent_colorkey_frame(self):
        inp = Path(__file__).resolve().parents[1] / "assets" / "avatar-2d" / "Rose.inp"
        renderer = RosePuppetRenderer(str(inp), width=160, height=150)
        rgb = renderer.render_colorkey_rgb()
        self.assertEqual(rgb.size, (160, 150))
        # Outer corner pixel is exact colorkey #010203 -> (1, 2, 3) for Win32 transparency
        self.assertEqual(rgb.getpixel((2, 2)), (1, 2, 3))
        # Center of character is non-transparent
        self.assertNotEqual(rgb.getpixel((80, 90)), (1, 2, 3))

    def test_hud_controller_respects_disable_env_and_state_updates(self):
        with patch.dict(os.environ, {"ROSE_DISABLE_DESKTOP_HUD": "1"}):
            ctl = DesktopHudController(http_port=8765)
            ctl.update_live_state(state="speaking", muted=True, mic_amp=0.35, speaker_amp=0.6, active_workers=2)
            self.assertEqual(ctl._state, "speaking")
            self.assertTrue(ctl._muted)
            self.assertEqual(ctl._mic_amp, 0.35)
            self.assertEqual(ctl._active_workers, 2)
            res = ctl.show()
            self.assertTrue(res["ok"])
            self.assertTrue(res["disabled"])
            self.assertFalse(ctl.is_open())

    def test_native_tk_hud_thread_stays_alive_when_shown(self):
        if os.name != "nt":
            self.skipTest("Windows-only native Tk colorkey HUD test")
        with patch.dict(os.environ, {"ROSE_DISABLE_DESKTOP_HUD": ""}):
            ctl = DesktopHudController(http_port=8765)
            try:
                res = ctl.show()
                self.assertTrue(res.get("ok"), res)
                self.assertTrue(res.get("open"), res)
                self.assertEqual(ctl._last_error, "")
                self.assertTrue(ctl.is_open())
            finally:
                ctl.shutdown()

    def test_toggle_voice_from_hud_enables_pc_audio_when_headless(self):
        from unittest.mock import AsyncMock
        from src.app import RosePcBackend
        import tempfile

        with patch.dict(os.environ, {"ROSE_DISABLE_DESKTOP_HUD": "1", "ROSE_DISABLE_CLICK_OVERLAY": "1"}):
            with tempfile.TemporaryDirectory() as tmp:
                with patch.dict(os.environ, {"ROSE_WORKSPACE_ROOT": tmp}):
                    b = RosePcBackend()
                    try:
                        b.settings.local_mic_input = False
                        b.settings.local_speaker_playback = False
                        # Test key only; never let env overrides put a
                        # real key back (same guard as local-mic tests).
                        b._refresh_env_settings = lambda: None
                        b.settings.api_key = "test-key"
                        with patch.object(b.live_client, "run_session", new=AsyncMock()):
                            with patch.object(b, "_start_audio_engine", return_value="pc_mic"):
                                res = b.toggle_voice_from_hud()
                                # Session-scoped PC audio only: the
                                # persisted Settings toggles must NOT
                                # flip (the old flip leaked into
                                # settings.json on the next save).
                                self.assertFalse(b.settings.local_mic_input)
                                self.assertFalse(b.settings.local_speaker_playback)
                                self.assertTrue(b._session_pc_audio)
                                self.assertTrue(b._mic_input_wanted())
                                self.assertTrue(b._speaker_wanted())
                                self.assertTrue(res["ok"], res)
                                # Calling toggle again turns Voice Mode OFF cleanly
                                res2 = b.toggle_voice_from_hud()
                                self.assertTrue(res2["ok"], res2)
                                self.assertEqual(b.state, "idle")
                    finally:
                        b.stop_all()

    def test_hud_http_and_ws_endpoints_work_end_to_end(self):
        import asyncio
        import json
        import threading
        import time
        import tempfile
        from http.server import ThreadingHTTPServer
        from unittest.mock import AsyncMock
        import requests
        from websockets.sync.client import connect
        from src.app import RosePcBackend, _run_ws_server, make_http_handler

        with patch.dict(os.environ, {"ROSE_DISABLE_DESKTOP_HUD": "1", "ROSE_DISABLE_CLICK_OVERLAY": "1"}):
            with tempfile.TemporaryDirectory() as tmp:
                with patch.dict(os.environ, {"ROSE_WORKSPACE_ROOT": tmp}):
                    b = RosePcBackend(http_port=0, ws_port=0)
                    httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_http_handler(b))
                    http_port = httpd.server_address[1]
                    b.http_port = http_port
                    # Pick a free WS port via temporary socket
                    import socket as _sock
                    with _sock.socket() as s:
                        s.bind(("127.0.0.1", 0))
                        ws_port = s.getsockname()[1]
                    b.ws_port = ws_port

                    threading.Thread(target=httpd.serve_forever, daemon=True).start()
                    threading.Thread(target=lambda: asyncio.run(_run_ws_server(b)), daemon=True).start()
                    time.sleep(0.35)
                    try:
                        ws_origin = f"http://127.0.0.1:{http_port}"
                        with connect(f"ws://127.0.0.1:{ws_port}", origin=ws_origin, open_timeout=3) as ws:
                            first = json.loads(ws.recv(timeout=2))
                            self.assertEqual(first["type"], "snapshot")

                            r_mute = requests.post(
                                f"http://127.0.0.1:{http_port}/api/session/mute",
                                json={},
                                timeout=3,
                            )
                            self.assertEqual(r_mute.status_code, 200)
                            self.assertTrue(r_mute.json()["muted"])

                            seen_muted = False
                            for _ in range(5):
                                m = json.loads(ws.recv(timeout=2))
                                if m.get("type") == "state" and m.get("muted") is True:
                                    seen_muted = True
                                    break
                            self.assertTrue(seen_muted)

                            with patch.object(b.live_client, "run_session", new=AsyncMock()):
                                with patch.object(b, "_start_audio_engine", return_value="pc_mic"):
                                    r_v = requests.post(
                                        f"http://127.0.0.1:{http_port}/api/desktop-hud/voice-toggle",
                                        json={},
                                        timeout=3,
                                    )
                                    self.assertEqual(r_v.status_code, 200)
                                    self.assertTrue(r_v.json()["ok"])
                    finally:
                        b.stop_all()
                        httpd.shutdown()
                        httpd.server_close()

    def test_floating_hud_off_by_default_saved_choice_respected(self):
        try:
            from src.voice.gemini_live import PcSettings
        except ModuleNotFoundError as exc:  # Linux VM lacks Windows/voice deps
            self.skipTest(f"PcSettings deps unavailable here: {exc.name}")

        # Fresh install / no saved preference: widget stays off.
        self.assertFalse(PcSettings().floating_hud_on_start)
        self.assertFalse(PcSettings.from_dict({}).floating_hud_on_start)
        # Explicit saved choice wins either way.
        self.assertTrue(
            PcSettings.from_dict({"floating_hud_on_start": True}).floating_hud_on_start
        )
        self.assertFalse(
            PcSettings.from_dict({"floating_hud_on_start": False}).floating_hud_on_start
        )

    def test_avatar_2d_files_present(self):
        root = Path(__file__).resolve().parents[1] / "assets" / "avatar-2d"
        self.assertTrue((root / "Rose.html").is_file())
        self.assertTrue((root / "Rose-preview.webp").is_file())
        self.assertTrue((root / "Rose.inp").is_file())


if __name__ == "__main__":
    unittest.main()
