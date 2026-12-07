"""Tests for Chrome tab reuse (no duplicate tab spam), OCR form-fill safety, and on-demand domain skill activation."""
import os
import unittest
from unittest.mock import patch

os.environ.setdefault("ROSE_DISABLE_CLICK_OVERLAY", "1")
os.environ.setdefault("ROSE_DISABLE_DESKTOP_HUD", "1")

from src.automation.browser_provider import BrowserProvider, _tab_matches_target
from src.automation.pc_controller import PcController
from src.voice.gemini_live import GeminiLivePcClient, PcSettings


class TestChromeTabReuseAndAntiSpam(unittest.TestCase):
    def test_tab_matching_handles_youtube_studio_and_domains(self):
        self.assertTrue(_tab_matches_target("https://studio.youtube.com", "Channel dashboard - YouTube Studio"))
        self.assertTrue(
            _tab_matches_target(
                "https://studio.youtube.com",
                "Some title",
                tab_url="studio.youtube.com/channel/UCKSlrum22vKB6kODnkuhEVA",
            )
        )
        self.assertFalse(_tab_matches_target("https://github.com/er-sunny-me/elora", "YouTube Studio"))

    def test_open_url_reuses_already_active_or_open_tab_instead_of_spawning(self):
        bp = BrowserProvider(profile_getter=lambda: "Profile 1", headed_getter=lambda: True)
        bp.chrome_exe = r"C:\Program Files\Google\Chrome\Application\chrome.exe"

        with patch.object(bp, "is_cdp_attached", return_value=False), patch.object(
            bp, "_is_real_chrome_running", return_value=True
        ), patch.object(
            bp,
            "list_real_chrome_tabs",
            return_value={
                "ok": True,
                "activeUrl": "studio.youtube.com/channel/UCKSlrum22vKB6kODnkuhEVA",
                "activeTitle": "Channel content - YouTube Studio - Google Chrome",
                "tabs": [
                    {"index": 1, "title": "Google Search", "active": False, "hwnd": 100},
                    {"index": 2, "title": "Channel content - YouTube Studio", "active": True, "hwnd": 100},
                ],
            },
        ), patch.object(bp, "open_in_real_chrome") as mock_open:
            res = bp.open_url("https://studio.youtube.com")
            self.assertTrue(res["ok"])
            self.assertTrue(res["reusedExistingTab"])
            self.assertTrue(res["alreadyActive"])
            mock_open.assert_not_called()

        # When tab exists in background, switches instead of spawning
        with patch.object(bp, "is_cdp_attached", return_value=False), patch.object(
            bp, "_is_real_chrome_running", return_value=True
        ), patch.object(
            bp,
            "list_real_chrome_tabs",
            return_value={
                "ok": True,
                "activeUrl": "google.com",
                "activeTitle": "Google - Google Chrome",
                "tabs": [
                    {"index": 1, "title": "Google", "active": True, "hwnd": 100},
                    {"index": 2, "title": "Channel content - YouTube Studio", "active": False, "hwnd": 100},
                ],
            },
        ), patch.object(
            bp,
            "switch_real_chrome_tab",
            return_value={"ok": True, "switched": True, "title": "Channel content - YouTube Studio", "activeUrl": "studio.youtube.com"},
        ) as mock_switch, patch.object(bp, "open_in_real_chrome") as mock_open:
            res2 = bp.open_url("https://studio.youtube.com")
            self.assertTrue(res2["ok"])
            self.assertTrue(res2["reusedExistingTab"])
            mock_switch.assert_called_once_with("Channel content - YouTube Studio")
            mock_open.assert_not_called()

    def test_open_url_antispam_prevents_rapid_duplicate_tab(self):
        bp = BrowserProvider(profile_getter=lambda: "Profile 1", headed_getter=lambda: True)
        bp.chrome_exe = r"C:\Program Files\Google\Chrome\Application\chrome.exe"

        with patch.object(bp, "is_cdp_attached", return_value=False), patch.object(
            bp, "_is_real_chrome_running", return_value=True
        ), patch.object(
            bp, "list_real_chrome_tabs", return_value={"ok": False, "tabs": [], "activeUrl": ""}
        ), patch.object(
            bp, "open_in_real_chrome", return_value={"ok": True, "profile": "Profile 1", "url": "https://example.com"}
        ) as mock_open:
            r1 = bp.open_url("https://example.com")
            r2 = bp.open_url("https://example.com")
            self.assertTrue(r1["ok"])
            self.assertTrue(r2["ok"])
            self.assertTrue(r2.get("antiSpamGuard"))
            mock_open.assert_called_once()

    def test_same_chrome_browser_fill_rejects_unresolvable_selector(self):
        bp = BrowserProvider(profile_getter=lambda: "Profile 1", headed_getter=lambda: True)
        bp.chrome_exe = r"C:\Program Files\Google\Chrome\Application\chrome.exe"
        ctrl = PcController(lambda: False, lambda _: None, browser_provider=bp)

        with patch.object(bp, "should_use_same_chrome_direct", return_value=True), patch.object(
            ctrl, "_focus_chrome_window", return_value=True
        ):
            bad_res = ctrl.execute("browser_fill", {"target": "@e3", "text": "My Video Title"})
            self.assertFalse(bad_res["ok"])
            self.assertFalse(bad_res.get("verified", True))


class TestOnDemandSkillSplitting(unittest.TestCase):
    def test_use_skill_and_auto_attach_once_per_domain(self):
        ctrl = PcController(lambda: False, lambda _: None)
        ctrl.reset_active_skills()

        # First explicit use_skill loads browser-automation instructions
        res = ctrl.execute("use_skill", {"slug": "browser-automation"})
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["slug"], "browser-automation")
        self.assertIn("REUSE EXISTING TABS", res["instructions"])

        # Subsequent browser calls don't duplicate activatedSkill, while windows domain still lazy-loads once
        with patch.object(ctrl, "list_open_windows", return_value=[{"title": "Discord", "hwnd": 1}]):
            win_res = ctrl.execute("focus_window", {"titleQuery": "nonexistent-window-xyz"})
            self.assertIn("activatedSkill", win_res)
            self.assertEqual(win_res["activatedSkill"]["name"], "windows-desktop-control")

            win_res2 = ctrl.execute("focus_window", {"titleQuery": "nonexistent-window-xyz"})
            self.assertNotIn("activatedSkill", win_res2)

        # Reset clears session skill cache cleanly
        ctrl.reset_active_skills()
        with patch.object(ctrl, "list_open_windows", return_value=[]):
            win_res3 = ctrl.execute("focus_window", {"titleQuery": "nonexistent-window-xyz"})
            self.assertIn("activatedSkill", win_res3)

    def test_system_prompt_is_slim_and_uses_skill_catalog(self):
        client = GeminiLivePcClient()
        prompt = client._build_system_prompt(PcSettings())
        self.assertIn("ON-DEMAND DOMAIN SKILLS", prompt)
        self.assertIn("browser-automation", prompt)
        self.assertIn("windows-desktop-control", prompt)
        self.assertIn("pc-agents-orchestration", prompt)
        self.assertIn("vault-memory-cron", prompt)
        # Domain-specific verbose rules stay in SKILL.md instead of cluttering the core prompt
        self.assertNotIn("Quick Switcher", prompt)
        self.assertNotIn("@hermes/cli", prompt)


if __name__ == "__main__":
    unittest.main()
