import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from desktop_hud import DesktopHudController, EloraPuppetRenderer, build_desktop_hud_html


class TestDesktopHud(unittest.TestCase):
    def test_hud_html_embeds_2d_avatar_and_ports(self):
        html = build_desktop_hud_html(http_port=8765, ws_port=8766)
        self.assertIn("/avatar-2d/Elora.html?transparent=1", html)
        self.assertIn("ws://127.0.0.1:8766", html)
        self.assertIn("eloraAvatar", html)
        self.assertIn("bottom-dock", html)
        self.assertIn("model-stage", html)
        self.assertIn("/api/chat", html)

    def test_native_puppet_renderer_produces_transparent_colorkey_frame(self):
        inp = Path(__file__).resolve().parents[1] / "avatar-2d" / "Elora.inp"
        renderer = EloraPuppetRenderer(str(inp), width=160, height=150)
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

    def test_toggle_voice_from_hud_enables_pc_audio_when_headless(self):
        from unittest.mock import AsyncMock
        from app import RosePcBackend
        import tempfile

        with patch.dict(os.environ, {"ROSE_DISABLE_DESKTOP_HUD": "1", "ROSE_DISABLE_CLICK_OVERLAY": "1"}):
            with tempfile.TemporaryDirectory() as tmp:
                with patch.dict(os.environ, {"ROSE_WORKSPACE_ROOT": tmp}):
                    b = RosePcBackend()
                    try:
                        b.settings.local_mic_input = False
                        with patch.object(b.live_client, "run_session", new=AsyncMock()):
                            with patch.object(b, "_start_audio_engine", return_value="pc_mic"):
                                res = b.toggle_voice_from_hud()
                                self.assertTrue(b.settings.local_mic_input)
                                self.assertTrue(b.settings.local_speaker_playback)
                                self.assertTrue(res["ok"], res)
                                # Calling toggle again turns Voice Mode OFF cleanly
                                res2 = b.toggle_voice_from_hud()
                                self.assertTrue(res2["ok"], res2)
                                self.assertEqual(b.state, "idle")
                    finally:
                        b.stop_all()

    def test_avatar_2d_files_present(self):
        root = Path(__file__).resolve().parents[1] / "avatar-2d"
        self.assertTrue((root / "Elora.html").is_file())
        self.assertTrue((root / "Elora-preview.webp").is_file())
        self.assertTrue((root / "Elora.inp").is_file())


if __name__ == "__main__":
    unittest.main()
