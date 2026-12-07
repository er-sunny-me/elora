import os
import sys
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.core.click_overlay import AgentControlBanner, ClickHighlightOverlay
from src.voice.gemini_live import PcSettings
from src.automation.pc_controller import PcController


class TestClickOverlay(unittest.TestCase):
    def test_settings_default_and_from_dict(self):
        default_s = PcSettings()
        self.assertTrue(default_s.click_overlay_enabled)
        off_s = PcSettings.from_dict({"click_overlay_enabled": False})
        self.assertFalse(off_s.click_overlay_enabled)

    def test_overlay_respects_env_and_disabled_getter(self):
        with patch.dict(os.environ, {"ROSE_DISABLE_CLICK_OVERLAY": "1"}):
            ov = ClickHighlightOverlay(enabled=True)
            self.assertFalse(ov.show_click(100, 200, label="test"))

        with patch.dict(os.environ, {"ROSE_DISABLE_CLICK_OVERLAY": ""}):
            ov_off = ClickHighlightOverlay(enabled_getter=lambda: False)
            self.assertFalse(ov_off.show_click(100, 200, label="test"))

    def test_overlay_enqueues_click_and_controller_flashes_ring(self):
        with patch.dict(os.environ, {"ROSE_DISABLE_CLICK_OVERLAY": ""}):
            ov = ClickHighlightOverlay(enabled=True)
            with patch.object(ov, "_ensure_thread", return_value=True):
                ok = ov.show_click(320, 480, label="Submit")
                self.assertTrue(ok)
                self.assertEqual(ov._dispatched_count, 1)
            ov.close()

        mock_ov = Mock()
        ctrl = PcController(
            should_send_screenshots=lambda: False,
            send_video_frame=lambda _b: None,
            click_overlay=mock_ov,
            approval_level=lambda: "full_access",
        )
        with patch("src.automation.pc_controller.pyautogui") as mock_pag:
            res = ctrl.execute("click_coordinates", {"x": 250, "y": 400, "button": "left"})
        self.assertTrue(res.get("ok"), res)
        mock_pag.click.assert_called_once_with(x=250, y=400, clicks=1, button="left")
        mock_ov.show_click.assert_called_once()
        args, _ = mock_ov.show_click.call_args
        self.assertEqual(args[0], 250)
        self.assertEqual(args[1], 400)

    def test_agent_control_banner_respects_env_and_shows_label(self):
        with patch.dict(os.environ, {"ROSE_DISABLE_CLICK_OVERLAY": "1"}):
            b = AgentControlBanner(enabled=True)
            self.assertFalse(b.show((0, 0, 1280, 720), label="Controlled by Agent"))

        with patch.dict(os.environ, {"ROSE_DISABLE_CLICK_OVERLAY": ""}):
            b = AgentControlBanner(enabled=True)
            with patch.object(b, "_ensure_thread", return_value=True):
                self.assertTrue(b.show((10, 10, 1000, 700), label="Controlled by Agent"))
                self.assertTrue(b._visible)
            b.close()


if __name__ == "__main__":
    unittest.main()
