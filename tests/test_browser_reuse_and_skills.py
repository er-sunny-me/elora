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
        # CRITICAL regression guard: studio.youtube.com must NEVER match a regular youtube.com video tab
        self.assertFalse(
            _tab_matches_target(
                "https://studio.youtube.com",
                "(1370) Lyrical: Chammak Challo | Ra One - YouTube - Audio playing",
            )
        )
        self.assertFalse(
            _tab_matches_target(
                "https://studio.youtube.com",
                "(1370) Lyrical: Chammak Challo - YouTube",
                tab_url="youtube.com/watch?v=oAVhUAaVCVQ",
            )
        )
        self.assertTrue(
            _tab_matches_target(
                "https://studio.youtube.com",
                "Some title",
                tab_url="studio.youtube.com/channel/UCKSlrum22vKB6kODnkuhEVA",
            )
        )
        self.assertFalse(_tab_matches_target("https://github.com/er-sunny-me/rose-pc", "YouTube Studio"))

    def test_match_tab_query_handles_youtube_creator_studio_alias(self):
        tabs = [
            {"index": 1, "title": "(1370) Lyrical: Chammak Challo - YouTube - Audio playing", "active": True, "hwnd": 1},
            {"index": 2, "title": "er-sunny-me/rose-pc", "active": False, "hwnd": 1},
            {"index": 3, "title": "Google Keep", "active": False, "hwnd": 1},
            {"index": 4, "title": "Channel dashboard - YouTube Studio", "active": False, "hwnd": 1},
        ]
        hit = BrowserProvider._match_tab_query("YouTube Creator Studio", tabs)
        self.assertIsNotNone(hit)
        self.assertEqual(hit["title"], "Channel dashboard - YouTube Studio")

    def test_same_chrome_browser_click_resolves_element_ref_or_rejects_missing_ref(self):
        bp = BrowserProvider(profile_getter=lambda: "Profile 1", headed_getter=lambda: True)
        bp.chrome_exe = r"C:\Program Files\Google\Chrome\Application\chrome.exe"
        ctrl = PcController(lambda: False, lambda _: None, browser_provider=bp)
        ctrl._last_elements["e8"] = {"id": "e8", "name": "Create", "type": "Button", "center": [500, 120]}

        with patch.object(bp, "should_use_same_chrome_direct", return_value=True), patch.object(
            ctrl, "_focus_chrome_window", return_value=True
        ):
            # When e99 is missing, rejects cleanly instead of OCR-searching literal "@e99"
            miss = ctrl.execute("browser_click", {"target": "@e99"})
            self.assertFalse(miss["ok"])
            self.assertIn("not in Chrome's current elements", miss["error"])

        # When e8 IS in _last_elements, resolves to click_element(elementId='e8')
        calls = []
        orig_inner = ctrl._execute_inner

        def fake_inner(n, a):
            if n == "click_element":
                calls.append((n, a))
                return {"ok": True, "verified": True, "elementId": a.get("elementId")}
            return orig_inner(n, a)

        with patch.object(bp, "should_use_same_chrome_direct", return_value=True), patch.object(
            ctrl, "_focus_chrome_window", return_value=True
        ), patch.object(ctrl, "_execute_inner", side_effect=fake_inner):
            hit = ctrl.execute("browser_click", {"target": "@e8"})
            self.assertTrue(hit["ok"], hit)
            self.assertEqual(calls, [("click_element", {"elementId": "e8"})])

    def test_ocr_screen_lines_crop_rect_offsets_coordinates(self):
        from PIL import Image

        ctrl = PcController(lambda: False, lambda _: None)

        class _FakeShot:
            def __init__(self, w, h):
                self.size = (w, h)
                self.bgra = b"\x00\x00\x00\xff" * (w * h)

        class _FakeSct:
            monitors = [{"left": 0, "top": 0, "width": 1920, "height": 1080}, {"left": 0, "top": 0, "width": 1920, "height": 1080}]

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def grab(self, mon):
                return _FakeShot(mon["width"], mon["height"])

        recorded = {}

        def fake_run_ocr(path, left_off=0, top_off=0):
            with Image.open(path) as im:
                recorded["crop_size"] = im.size
            recorded["left_off"] = left_off
            recorded["top_off"] = top_off
            return {"ok": True, "lines": [{"text": "Create", "cx": 50 + left_off, "cy": 30 + top_off}]}

        with patch("src.automation.pc_controller.mss.mss", return_value=_FakeSct()), patch.object(
            ctrl, "_run_ocr_on_image_file", side_effect=fake_run_ocr
        ):
            out = ctrl._ocr_screen_lines(crop_rect=(400, 100, 1400, 900))
            self.assertTrue(out["ok"])
            self.assertEqual(recorded["crop_size"], (1000, 800))
            self.assertEqual(recorded["left_off"], 400)
            self.assertEqual(recorded["top_off"], 100)
            self.assertEqual(out["lines"][0]["cx"], 450)
            self.assertEqual(out["lines"][0]["cy"], 130)

    def test_browser_fill_refuses_fake_verified_when_text_not_observed(self):
        bp = BrowserProvider(profile_getter=lambda: "Profile 1", headed_getter=lambda: True)
        bp.chrome_exe = r"C:\Program Files\Google\Chrome\Application\chrome.exe"
        ctrl = PcController(lambda: False, lambda _: None, browser_provider=bp)

        same_thumb = b"\x80" * (96 * 54)
        with patch.object(bp, "should_use_same_chrome_direct", return_value=True), patch.object(
            ctrl, "_focus_chrome_window", return_value=True
        ), patch.object(
            ctrl, "_capture_screen_thumb", return_value=same_thumb
        ), patch.object(
            ctrl, "_ocr_chrome_lines", return_value={"ok": True, "lines": [{"text": "Video details", "cx": 100, "cy": 200}]}
        ), patch("src.automation.pc_controller.pyperclip"), patch("src.automation.pc_controller.pyautogui"):
            # Click succeeds on Description, paste runs, but OCR shows unrelated screen & pixels unchanged -> must NOT claim verified=True
            orig_exec = ctrl._execute_inner

            def fake_inner(n, a):
                if n == "click_screen_text":
                    return {"ok": True, "verified": True}
                return orig_exec(n, a)

            with patch.object(ctrl, "_execute_inner", side_effect=fake_inner):
                unverified = ctrl.execute("browser_fill", {"target": "Description", "text": "Control PC using n8n"})
                self.assertTrue(unverified["ok"])
                self.assertFalse(unverified["verified"])
                self.assertTrue(unverified.get("doNotClaimDone"))
                self.assertTrue(unverified.get("nothingChangedOnScreen"))

        # Now OCR DOES show the typed snippet -> verified=True and textObserved=True
        with patch.object(bp, "should_use_same_chrome_direct", return_value=True), patch.object(
            ctrl, "_focus_chrome_window", return_value=True
        ), patch.object(
            ctrl, "_capture_screen_thumb", return_value=same_thumb
        ), patch.object(
            ctrl,
            "_ocr_chrome_lines",
            return_value={"ok": True, "lines": [{"text": "Control PC using n8n workflow", "cx": 200, "cy": 400}]},
        ), patch("src.automation.pc_controller.pyperclip"), patch("src.automation.pc_controller.pyautogui"):
            orig_exec = ctrl._execute_inner

            def fake_inner2(n, a):
                if n == "click_screen_text":
                    return {"ok": True, "verified": True}
                return orig_exec(n, a)

            with patch.object(ctrl, "_execute_inner", side_effect=fake_inner2):
                ok_res = ctrl.execute("browser_fill", {"target": "Tell viewers about your video", "text": "Control PC using n8n"})
                self.assertTrue(ok_res["ok"])
                self.assertTrue(ok_res["verified"])
                self.assertTrue(ok_res["textObserved"])
                self.assertNotIn("doNotClaimDone", ok_res)

    def test_ocr_chrome_lines_body_only_skips_chrome_tab_strip(self):
        ctrl = PcController(lambda: False, lambda _: None)
        with patch.object(ctrl, "_get_chrome_window_rect", return_value=(100, 50, 1500, 950)), patch.object(
            ctrl, "_ocr_screen_lines", return_value={"ok": True, "lines": []}
        ) as mock_ocr:
            ctrl._ocr_chrome_lines(body_only=True)
            mock_ocr.assert_called_once_with(crop_rect=(100, 160, 1500, 950))

    def test_agent_banner_shown_on_browser_tools_and_hidden_on_close(self):
        bp = BrowserProvider(profile_getter=lambda: "Profile 1", headed_getter=lambda: True)
        bp.chrome_exe = r"C:\Program Files\Google\Chrome\Application\chrome.exe"
        ctrl = PcController(lambda: False, lambda _: None, browser_provider=bp)

        with patch.object(ctrl.agent_banner, "show", return_value=True) as mock_show, patch.object(
            ctrl.agent_banner, "hide", return_value=True
        ) as mock_hide, patch.object(
            bp, "should_use_same_chrome_direct", return_value=True
        ), patch.object(
            ctrl, "_focus_chrome_window", return_value=True
        ), patch.object(
            bp, "list_real_chrome_tabs", return_value={"ok": True, "tabs": [{"index": 1, "title": "Google Keep", "active": True}]}
        ), patch.object(bp, "close", return_value={"ok": True}):
            ctrl.execute("browser_tabs", {"action": "list"})
            mock_show.assert_called()
            ctrl.execute("browser_close", {})
            mock_hide.assert_called_once()

    def test_system_prompt_enforces_silent_execution_until_done(self):
        prompt = GeminiLivePcClient()._build_system_prompt(PcSettings())
        self.assertIn("ACT DIRECTLY & SILENTLY UNTIL DONE", prompt)

    def test_browser_scroll_uses_wheel_delta_120_and_moves_into_viewport(self):
        bp = BrowserProvider(profile_getter=lambda: "Profile 1", headed_getter=lambda: True)
        bp.chrome_exe = r"C:\Program Files\Google\Chrome\Application\chrome.exe"
        ctrl = PcController(lambda: False, lambda _: None, browser_provider=bp)

        scroll_calls = []
        with patch.object(bp, "should_use_same_chrome_direct", return_value=True), patch.object(
            ctrl, "_focus_chrome_window", return_value=True
        ), patch.object(
            ctrl, "_get_chrome_window_rect", return_value=(100, 50, 1500, 950)
        ), patch.object(
            ctrl, "_capture_screen_thumb", side_effect=[b"\x10" * (96 * 54), b"\x80" * (96 * 54)]
        ), patch.object(
            ctrl, "_ocr_chrome_lines", return_value={"ok": True, "lines": [{"text": "Scrolled content"}]}
        ), patch("src.automation.pc_controller.pyautogui") as mock_pag:
            mock_pag.position.return_value = (10, 10)  # outside Chrome viewport
            mock_pag.scroll.side_effect = lambda val: scroll_calls.append(val)
            res = ctrl.execute("browser_scroll", {"direction": "down", "pixels": 700})
            self.assertTrue(res["ok"])
            self.assertTrue(res["verified"])
            mock_pag.moveTo.assert_called_once()
            self.assertEqual(len(scroll_calls), 3)
            self.assertGreaterEqual(sum(abs(x) for x in scroll_calls), 720)

    def test_focus_window_never_calls_sw_restore_on_non_minimized_window(self):
        ctrl = PcController(lambda: False, lambda _: None)
        with patch.object(ctrl, "list_open_windows", return_value=[{"hwnd": 12345, "title": "Google Chrome"}]), patch(
            "src.automation.pc_controller.user32"
        ) as mock_u32:
            mock_u32.IsIconic.return_value = 0  # already visible / maximized
            mock_u32.GetForegroundWindow.return_value = 12345
            res = ctrl.execute("focus_window", {"titleQuery": "chrome"})
            self.assertTrue(res["ok"])
            mock_u32.ShowWindow.assert_not_called()
            mock_u32.SetForegroundWindow.assert_called_once_with(12345)

    def test_deep_research_routes_to_multi_agent_and_inspects_five_plus_sites(self):
        from src.intelligence.multi_agent import DecisionEngine, MultiAgentCoordinator, classify_task_speed

        self.assertEqual(classify_task_speed("research best local LLM runners"), "heavy")
        dec = DecisionEngine().decide("research best local LLM runners", requested_mode="auto")
        self.assertEqual(dec["execution_mode"], "multi_agent")
        self.assertIn("research", dec["selected_agents"])
        self.assertIn("judge", dec["selected_agents"])

        # Coordinator research worker fetches >= 5 distinct websites
        mock_ctrl = type(
            "_Ctrl",
            (),
            {
                "execute": lambda self_c, name, args: (
                    {"ok": True, "hermesInstalled": False}
                    if name == "discover_pc_agents"
                    else (
                        {"ok": True, "memories": [{"content": "Builds n8n AI tools"}]}
                        if name == "search_memory"
                        else (
                            {
                                "ok": True,
                                "results": [
                                    {"url": "https://site1.example.com/a", "title": "S1"},
                                    {"url": "https://site2.example.org/b", "title": "S2"},
                                    {"url": "https://site3.example.net/c", "title": "S3"},
                                    {"url": "https://site4.example.io/d", "title": "S4"},
                                    {"url": "https://site5.example.dev/e", "title": "S5"},
                                    {"url": "https://site6.example.ai/f", "title": "S6"},
                                ],
                            }
                            if name == "web_search"
                            else (
                                {"ok": True, "briefs": []}
                                if name == "research_brief"
                                else {"ok": True, "title": "Page", "content": f"Verified detail from {args.get('url')}"}
                            )
                        )
                    )
                )
            },
        )()
        coord = MultiAgentCoordinator(controller=mock_ctrl)
        out = coord._default_execute_node(
            {
                "objective": "Research local LLM runners",
                "taskId": "r1",
                "assignedAgent": "research",
                "assignedModel": "local_heuristic",
            },
            {},
            [0],
        )
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["provider"], "multi_source_research")
        self.assertGreaterEqual(out["distinctWebsitesCount"], 5)
        self.assertGreaterEqual(len(out["sources"]), 5)
        self.assertGreaterEqual(len(out["fetchedPages"]), 5)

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
