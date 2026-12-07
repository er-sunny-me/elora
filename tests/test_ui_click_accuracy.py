"""Tests for word-level OCR targeting, screenshot coordinate scaling, and screen-diff click verification."""
import os
import unittest
from unittest.mock import patch

from src.automation.pc_controller import PcController


def _make_ctrl() -> PcController:
    c = PcController(lambda: False, lambda _: None)
    c.ui_sleep_fn = lambda _s: None
    c.click_overlay = None
    return c


class TestUiClickAccuracyAndVerify(unittest.TestCase):
    def test_word_level_ocr_targets_exact_word_not_row_center(self):
        lines = [
            {
                "text": "Home Messages Explore ALPHA",
                "cx": 360,
                "cy": 120,
                "words": [
                    {"t": "Home", "x1": 60, "y1": 110, "x2": 140, "y2": 130, "cx": 100, "cy": 120},
                    {"t": "Messages", "x1": 210, "y1": 110, "x2": 310, "y2": 130, "cx": 260, "cy": 120},
                    {"t": "Explore", "x1": 380, "y1": 110, "x2": 460, "y2": 130, "cx": 420, "cy": 120},
                    {"t": "ALPHA", "x1": 590, "y1": 110, "x2": 650, "y2": 130, "cx": 620, "cy": 120},
                ],
            },
            {
                "text": "Join First Group Voice",
                "cx": 180,
                "cy": 400,
                "words": [
                    {"t": "Join", "x1": 50, "y1": 390, "x2": 90, "y2": 410, "cx": 70, "cy": 400},
                    {"t": "First", "x1": 100, "y1": 390, "x2": 150, "y2": 410, "cx": 125, "cy": 400},
                    {"t": "Group", "x1": 160, "y1": 390, "x2": 240, "y2": 410, "cx": 200, "cy": 400},
                    {"t": "Voice", "x1": 250, "y1": 390, "x2": 310, "y2": 410, "cx": 280, "cy": 400},
                ],
            },
        ]
        hit_alpha, sc_a = PcController._match_ocr_phrase("ALPHA", lines)
        self.assertGreaterEqual(sc_a, 0.9)
        self.assertEqual(hit_alpha["cx"], 620)
        self.assertEqual(hit_alpha["cy"], 120)

        hit_msg, sc_m = PcController._match_ocr_phrase("Messages", lines)
        self.assertGreaterEqual(sc_m, 0.9)
        self.assertEqual(hit_msg["cx"], 260)

        hit_fg, sc_fg = PcController._match_ocr_phrase("First Group", lines)
        self.assertGreaterEqual(sc_fg, 0.95)
        self.assertEqual(hit_fg["cx"], (100 + 240) // 2)  # exact union of 'First' and 'Group'

    def test_click_coordinates_scales_screenshot_space(self):
        ctrl = _make_ctrl()
        ctrl._last_screenshot_size = (1280, 720)
        ctrl._last_monitor_rect = (0, 0, 1920, 1080)
        with patch("src.automation.pc_controller.pyautogui.click") as mock_click, \
                patch.object(ctrl, "_capture_screen_thumb", return_value=b"\x10" * 100):
            res = ctrl.execute("click_coordinates", {"x": 640, "y": 360, "coordSpace": "screenshot"})
        self.assertTrue(res["ok"])
        self.assertEqual((res["x"], res["y"]), (960, 540))
        mock_click.assert_called_once_with(x=960, y=540, clicks=1, button="left")

    def test_verify_ignores_badge_flicker_and_detects_real_pixel_diff(self):
        ctrl = _make_ctrl()
        before = bytes([50] * 100)
        unchanged = bytes([50] * 100)
        changed = bytes([50] * 85 + [220] * 15)  # 15% screen changed

        with patch.object(ctrl, "get_active_window_title", return_value="Instagram - Google Chrome"), \
                patch.object(ctrl, "_safe_window_titles", return_value={"Instagram - Google Chrome"}), \
                patch.object(ctrl, "_capture_screen_thumb", return_value=unchanged):
            v_miss = ctrl._click_verify_fields("(1) Instagram - Google Chrome", {"Instagram - Google Chrome"}, before_thumb=before)
        self.assertFalse(v_miss["verified"])
        self.assertTrue(v_miss["nothingChangedOnScreen"])
        self.assertIn("Nothing visibly changed", v_miss["verificationNote"])

        with patch.object(ctrl, "get_active_window_title", return_value="Instagram - Google Chrome"), \
                patch.object(ctrl, "_safe_window_titles", return_value={"Instagram - Google Chrome"}), \
                patch.object(ctrl, "_capture_screen_thumb", return_value=changed):
            v_hit = ctrl._click_verify_fields("Instagram - Google Chrome", {"Instagram - Google Chrome"}, before_thumb=before)
        self.assertTrue(v_hit["verified"])
        self.assertGreater(v_hit["screenDiff"], 0.1)

    def test_write_file_rejects_nonexistent_windows_user_dir(self):
        if os.name != "nt":
            self.skipTest("Windows path guard")
        ctrl = _make_ctrl()
        res = ctrl.execute("write_file", {"path": r"C:\Users\eoa_nonexistent_xyz_123\Desktop\feedback.txt", "content": "hi"})
        self.assertFalse(res["ok"])
        self.assertIn("does not exist", res["error"])


if __name__ == "__main__":
    unittest.main()
