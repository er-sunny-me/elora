import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from desktop_hud import DesktopHudController, build_desktop_hud_html


class TestDesktopHud(unittest.TestCase):
    def test_hud_html_embeds_2d_avatar_and_ports(self):
        html = build_desktop_hud_html(http_port=8765, ws_port=8766)
        self.assertIn("/avatar-2d/Elora.html?transparent=1", html)
        self.assertIn("ws://127.0.0.1:8766", html)
        self.assertIn("eloraAvatar", html)
        self.assertIn("bottom-dock", html)
        self.assertIn("model-stage", html)
        self.assertIn("/api/chat", html)

    def test_hud_controller_respects_disable_env(self):
        with patch.dict(os.environ, {"ROSE_DISABLE_DESKTOP_HUD": "1"}):
            ctl = DesktopHudController(http_port=8765)
            res = ctl.show()
            self.assertTrue(res["ok"])
            self.assertTrue(res["disabled"])
            self.assertFalse(ctl.is_open())

    def test_avatar_2d_files_present(self):
        root = Path(__file__).resolve().parents[1] / "avatar-2d"
        self.assertTrue((root / "Elora.html").is_file())
        self.assertTrue((root / "Elora-preview.webp").is_file())
        self.assertTrue((root / "Elora.inp").is_file())


if __name__ == "__main__":
    unittest.main()
