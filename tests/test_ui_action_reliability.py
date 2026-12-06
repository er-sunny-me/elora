"""Flaky UI actions: retry + verify-after-action (roadmap #5, Run 5).

All tests are offline and Linux-runnable: pyautogui/pyperclip/window
enumeration are mocked; no real clicks, keys or windows are touched.
"""
import sys
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from src.automation.pc_controller import PcController


def _ctrl(**kwargs):
    ctrl = PcController(lambda: False, lambda _: None, **kwargs)
    ctrl.ui_sleep_fn = Mock()  # never really wait in tests
    return ctrl


class UiRetryHelperTests(unittest.TestCase):
    def test_transient_oserror_retried_with_doubling_backoff(self):
        ctrl = _ctrl()
        sleeps = []
        ctrl.ui_sleep_fn = sleeps.append
        calls = {"n": 0}

        def flaky():
            calls["n"] += 1
            if calls["n"] < 3:
                raise OSError("display busy")

        ok, err, attempts = ctrl._retry_ui(flaky, "test_action")
        self.assertTrue(ok)
        self.assertIsNone(err)
        self.assertEqual(attempts, 3)
        self.assertEqual(calls["n"], 3)
        self.assertEqual(sleeps, [0.3, 0.6])  # ui_retry_delay, then doubled

    def test_transient_failure_exhausted_reports_attempts(self):
        ctrl = _ctrl()
        ok, err, attempts = ctrl._retry_ui(
            lambda: (_ for _ in ()).throw(OSError("display gone")), "test_action")
        self.assertFalse(ok)
        self.assertEqual(attempts, 3)
        self.assertIn("3 attempts", err)
        self.assertIn("display gone", err)

    def test_fatal_error_not_retried(self):
        ctrl = _ctrl()
        sleeps = []
        ctrl.ui_sleep_fn = sleeps.append
        with self.assertRaises(ValueError):
            ctrl._retry_ui(lambda: (_ for _ in ()).throw(ValueError("bad key")), "test_action")
        self.assertEqual(sleeps, [])  # no backoff sleep for a fatal error

    def test_single_attempt_when_configured(self):
        ctrl = _ctrl(ui_retry_attempts=1)
        calls = {"n": 0}

        def flaky():
            calls["n"] += 1
            raise OSError("boom")

        ok, _err, attempts = ctrl._retry_ui(flaky, "test_action")
        self.assertFalse(ok)
        self.assertEqual((attempts, calls["n"]), (1, 1))


class UiActionRetryTests(unittest.TestCase):
    def test_click_coordinates_retries_then_succeeds(self):
        ctrl = _ctrl()
        with patch("src.automation.pc_controller.pyautogui.click",
                   side_effect=[OSError("busy"), None]) as clk:
            res = ctrl.execute("click_coordinates", {"x": 100, "y": 200})
        self.assertTrue(res["ok"], res)
        self.assertEqual((res["attempts"], res["retried"]), (2, True))
        self.assertEqual(clk.call_count, 2)

    def test_click_coordinates_exhausted_returns_attempts(self):
        ctrl = _ctrl()
        with patch("src.automation.pc_controller.pyautogui.click", side_effect=OSError("gone")):
            res = ctrl.execute("click_coordinates", {"x": 100, "y": 200})
        self.assertFalse(res["ok"])
        self.assertEqual((res["attempts"], res["retried"]), (3, True))
        self.assertIn("3 attempts", res["error"])

    def test_click_element_coordinate_path_retries(self):
        ctrl = _ctrl()
        target = {"id": "e1", "name": "Save", "center": [100, 200]}
        ctrl._last_elements = {"e1": target}
        ctrl._observed_hwnd = 123
        with patch("src.automation.pc_controller.user32") as mock_user32, \
                patch.object(ctrl, "_collect_ui_elements", return_value=[target]), \
                patch("src.automation.pc_controller.pyautogui.click",
                      side_effect=[OSError("busy"), None]) as clk:
            mock_user32.GetForegroundWindow.return_value = 123
            res = ctrl.execute("click_element", {"elementId": "e1"})
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["attempts"], 2)
        self.assertEqual(clk.call_count, 2)

    def test_type_text_retries_write(self):
        ctrl = _ctrl()
        with patch("src.automation.pc_controller.pyautogui.write",
                   side_effect=[OSError("busy"), None]) as wr:
            res = ctrl.execute("type_text", {"text": "hello"})
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["attempts"], 2)
        wr.assert_called_with("hello", interval=0.015)

    def test_press_hotkey_exhausted(self):
        ctrl = _ctrl()
        with patch("src.automation.pc_controller.pyautogui.hotkey", side_effect=OSError("gone")):
            res = ctrl.execute("press_hotkey", {"keys": ["ctrl", "c"]})
        self.assertFalse(res["ok"])
        self.assertEqual(res["attempts"], 3)

    def test_move_drag_scroll_retry(self):
        ctrl = _ctrl()
        with patch("src.automation.pc_controller.pyautogui.moveTo",
                   side_effect=[OSError("busy"), None]):
            res = ctrl.execute("move_mouse", {"x": 10, "y": 20})
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["attempts"], 2)

        with patch("src.automation.pc_controller.pyautogui.moveTo"), \
                patch("src.automation.pc_controller.pyautogui.dragTo",
                      side_effect=[OSError("busy"), None]):
            res = ctrl.execute("drag_mouse",
                               {"startX": 0, "startY": 0, "endX": 50, "endY": 50})
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["attempts"], 2)

        with patch("src.automation.pc_controller.pyautogui.scroll",
                   side_effect=[OSError("busy"), None]):
            res = ctrl.execute("scroll_screen", {"direction": "down", "amount": 3})
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["attempts"], 2)

    def test_first_try_success_keeps_old_response_shape(self):
        ctrl = _ctrl()
        with patch("src.automation.pc_controller.pyautogui.click") as clk:
            res = ctrl.execute("click_coordinates", {"x": 5, "y": 6})
        self.assertTrue(res["ok"], res)
        self.assertNotIn("attempts", res)  # no retry happened: nothing new
        self.assertNotIn("retried", res)
        clk.assert_called_once_with(x=5, y=6, clicks=1, button="left")


class ClickScreenTextRescanTests(unittest.TestCase):
    def _fake_ocr(self, lines):
        return {"ok": True, "lines": lines}

    def test_ocr_rescan_finds_text_on_second_scan(self):
        ctrl = _ctrl()
        first = self._fake_ocr([{"text": "Something else", "cx": 10, "cy": 10}])
        second = self._fake_ocr([{"text": "Join Voice", "cx": 210, "cy": 460}])
        # Third scan = post-click verification: screen content changed.
        after = self._fake_ocr([{"text": "Voice connected", "cx": 210, "cy": 460}])
        with patch.object(ctrl, "_ocr_screen_lines",
                          side_effect=[first, second, after]) as ocr_mock, \
                patch("src.automation.pc_controller.pyautogui.click") as clk:
            res = ctrl.execute("click_screen_text", {"query": "Join Voice"})
        self.assertTrue(res["ok"], res)
        # 2 pre-click scans (find text) + 1 post-click verification scan.
        self.assertEqual(ocr_mock.call_count, 3)
        self.assertTrue(res["verified"], res)
        self.assertTrue(res["screenChanged"], res)
        clk.assert_called_once_with(x=210, y=460, clicks=1, button="left")

    def test_ocr_not_found_after_rescans(self):
        ctrl = _ctrl()
        no_match = self._fake_ocr([{"text": "Nothing here", "cx": 10, "cy": 10}])
        with patch.object(ctrl, "_ocr_screen_lines",
                          return_value=no_match) as ocr_mock, \
                patch("src.automation.pc_controller.pyautogui.click") as clk:
            res = ctrl.execute("click_screen_text", {"query": "Join Voice"})
        self.assertFalse(res["ok"])
        self.assertEqual(ocr_mock.call_count, 2)  # first scan + one re-scan
        clk.assert_not_called()

    def test_ocr_click_retries_transient_failure(self):
        ctrl = _ctrl()
        ocr = self._fake_ocr([{"text": "Join Voice", "cx": 210, "cy": 460}])
        with patch.object(ctrl, "_ocr_screen_lines", return_value=ocr), \
                patch("src.automation.pc_controller.pyautogui.click",
                      side_effect=[OSError("busy"), None]) as clk:
            res = ctrl.execute("click_screen_text", {"query": "Join Voice"})
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["attempts"], 2)
        self.assertEqual(clk.call_count, 2)


class OpenAppVerifyTests(unittest.TestCase):
    def test_launch_verified_by_new_window(self):
        ctrl = _ctrl()
        ctrl._start_apps_cache = [("Claude", "AnthropicPBC.Claude_fnn82j28hfe8t!Claude")]
        ctrl._start_apps_ts = 1e12
        windows = [[], [{"hwnd": 7, "title": "Claude"}]]
        with patch.object(ctrl, "_collect_shortcut_apps", return_value=[]), \
                patch("src.automation.pc_controller.subprocess.Popen"), \
                patch.object(ctrl, "list_open_windows",
                             side_effect=lambda: windows.pop(0) if windows else [{"hwnd": 7, "title": "Claude"}]):
            res = ctrl.execute("open_app", {"app": "Cloud Code"})
        self.assertTrue(res["ok"], res)
        self.assertTrue(res["verified"], res)
        self.assertEqual(res["observedWindow"], "Claude")

    def test_already_running_app_counts_as_verified(self):
        ctrl = _ctrl()
        ctrl._start_apps_cache = [("Claude", "AnthropicPBC.Claude_fnn82j28hfe8t!Claude")]
        ctrl._start_apps_ts = 1e12
        already = [{"hwnd": 7, "title": "Claude"}]
        with patch.object(ctrl, "_collect_shortcut_apps", return_value=[]), \
                patch("src.automation.pc_controller.subprocess.Popen"), \
                patch.object(ctrl, "list_open_windows", return_value=already):
            res = ctrl.execute("open_app", {"app": "Cloud Code"})
        self.assertTrue(res["ok"], res)
        self.assertTrue(res["verified"], res)

    def test_no_window_observed_stays_ok_but_unverified(self):
        ctrl = _ctrl()
        ctrl.app_verify_timeout = 0  # no real waiting in this test
        ctrl._start_apps_cache = [("Claude", "AnthropicPBC.Claude_fnn82j28hfe8t!Claude")]
        ctrl._start_apps_ts = 1e12
        with patch.object(ctrl, "_collect_shortcut_apps", return_value=[]), \
                patch("src.automation.pc_controller.subprocess.Popen"), \
                patch.object(ctrl, "list_open_windows", return_value=[]):
            res = ctrl.execute("open_app", {"app": "Cloud Code"})
        # Launch command ran; the window just never appeared — honest
        # report, not a fake failure.
        self.assertTrue(res["ok"], res)
        self.assertFalse(res["verified"], res)
        self.assertIn("verificationNote", res)

    def test_unlistable_windows_never_fail_a_launch(self):
        ctrl = _ctrl()
        ctrl._start_apps_cache = [("Claude", "AnthropicPBC.Claude_fnn82j28hfe8t!Claude")]
        ctrl._start_apps_ts = 1e12
        with patch.object(ctrl, "_collect_shortcut_apps", return_value=[]), \
                patch("src.automation.pc_controller.subprocess.Popen"), \
                patch.object(ctrl, "list_open_windows",
                             side_effect=AttributeError("no windll here")):
            res = ctrl.execute("open_app", {"app": "Cloud Code"})
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["launched"], "Claude")
        self.assertFalse(res["verified"], res)


class SetClipboardVerifyTests(unittest.TestCase):
    def test_set_clipboard_verified_by_readback(self):
        ctrl = _ctrl()
        with patch("src.automation.pc_controller.pyperclip.copy") as copy_mock, \
                patch("src.automation.pc_controller.pyperclip.paste", return_value="hello"):
            res = ctrl.execute("set_clipboard", {"text": "hello"})
        self.assertTrue(res["ok"], res)
        self.assertTrue(res["verified"], res)
        copy_mock.assert_called_once_with("hello")

    def test_set_clipboard_retries_once_on_mismatch(self):
        ctrl = _ctrl()
        with patch("src.automation.pc_controller.pyperclip.copy") as copy_mock, \
                patch("src.automation.pc_controller.pyperclip.paste",
                      side_effect=["stale", "hello"]):
            res = ctrl.execute("set_clipboard", {"text": "hello"})
        self.assertTrue(res["ok"], res)
        self.assertTrue(res["verified"], res)
        self.assertEqual(copy_mock.call_count, 2)

    def test_set_clipboard_persistent_mismatch_is_a_failure(self):
        ctrl = _ctrl()
        with patch("src.automation.pc_controller.pyperclip.copy"), \
                patch("src.automation.pc_controller.pyperclip.paste", return_value="stale"):
            res = ctrl.execute("set_clipboard", {"text": "hello"})
        self.assertFalse(res["ok"])
        self.assertFalse(res["verified"])


if __name__ == "__main__":
    unittest.main()
