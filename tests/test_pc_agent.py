import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.voice.gemini_live import DEFAULT_PC_MODELS, PcSettings  # noqa: E402
from src.voice.inception_client import convert_pc_tools_to_openai  # noqa: E402
from src.memory.memory_store import MemoryVectorStore  # noqa: E402
from src.automation.pc_controller import PC_TOOL_DECLARATIONS, PcController  # noqa: E402


class TestPcAgent(unittest.TestCase):
    def test_default_model_is_gemini_4_live(self):
        s = PcSettings()
        self.assertEqual(s.model_id, "gemini-4-live")
        self.assertEqual(DEFAULT_PC_MODELS[0], "gemini-4-live")
        self.assertEqual(s.inception_model_id, "mercury-3")
        self.assertEqual(s.mercury_reasoning_effort, "high")

    def test_tool_declarations_unique_and_complete(self):
        names = [t["name"] for t in PC_TOOL_DECLARATIONS]
        self.assertEqual(len(names), len(set(names)))
        for required in (
            "get_screen_state",
            "click_element",
            "type_text",
            "open_app",
            "run_powershell",
            "save_memory",
            "search_memory",
            "create_reminder_or_cron",
            "web_search",
            "fetch_webpage",
        ):
            self.assertIn(required, names)

    def test_sqlite_vector_memory_and_cron_scheduler(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = os.path.join(tmp, "test_mem.db")
            store = MemoryVectorStore(db_path=db_path)

            res1 = store.save_memory("Mera favourite coffee cold brew hai", category="preference", importance=5, use_api_embedding=False)
            res2 = store.save_memory("Rahul ka phone number 9876543210 hai", category="person", importance=4, use_api_embedding=False)
            self.assertTrue(res1["ok"] and res2["ok"])

            hits = store.search_memories("Rahul phone number", limit=2, use_api_embedding=False)
            self.assertGreaterEqual(len(hits), 1)
            self.assertIn("Rahul", hits[0]["content"])

            store.set_profile("name", "Rahul")
            self.assertEqual(store.get_profile()["name"], "Rahul")

            job = store.create_cron_job("Water Reminder", "Paani peelo", "once", "1m", auto_execute=False)
            self.assertTrue(job["ok"])
            self.assertEqual(len(store.list_cron_jobs()), 1)

            # Force past timestamp to verify poll_due_jobs
            due = store.poll_due_jobs(now_ms=job["nextRunAt"] + 1000)
            self.assertEqual(len(due), 1)
            self.assertEqual(due[0]["title"], "Water Reminder")
            # Once job becomes disabled after firing
            self.assertEqual(len(store.list_cron_jobs(include_disabled=False)), 0)

            cron_job = store.create_cron_job("Morning Brief", "News sunao", "cron", "30 8 * * *", auto_execute=True)
            self.assertTrue(cron_job["ok"])
            self.assertTrue(store.delete_cron_job(cron_job["id"]))

            rel_job = store.create_cron_job(
                "Open YouTube",
                "YouTube open karo",
                "relative",
                "in 2 minutes",
                auto_execute=True,
                action_type="open_app",
                action_target="YouTube",
            )
            self.assertTrue(rel_job["ok"])
            due_rel = store.poll_due_jobs(now_ms=rel_job["nextRunAt"] + 500)
            self.assertEqual(len(due_rel), 1)
            self.assertEqual(due_rel[0]["action_type"], "open_app")
            self.assertEqual(due_rel[0]["action_target"], "YouTube")

    def test_inception_openai_tool_conversion(self):
        tools = convert_pc_tools_to_openai()
        self.assertGreaterEqual(len(tools), 28)
        for t in tools:
            self.assertEqual(t["type"], "function")
            self.assertEqual(t["function"]["parameters"]["type"], "object")

    def test_pc_controller_system_and_file_tools(self):
        frames = []
        ctrl = PcController(
            should_send_screenshots=lambda: False,
            send_video_frame=lambda b64: frames.append(b64),
        )
        status = ctrl.execute("get_system_status", {})
        self.assertTrue(status["ok"])
        self.assertGreater(status["screenWidth"], 0)

        with tempfile.TemporaryDirectory() as tmp:
            p = os.path.join(tmp, "hello.txt")
            w = ctrl.execute("write_file", {"path": p, "content": "rose-pc-ok"})
            self.assertTrue(w["ok"])
            r = ctrl.execute("read_file", {"path": p})
            self.assertTrue(r["ok"])
            self.assertEqual(r["content"], "rose-pc-ok")

        ps = ctrl.execute("run_powershell", {"command": "Write-Output 'rose-ps-ok'"})
        self.assertTrue(ps["ok"])
        self.assertIn("rose-ps-ok", ps["stdout"])

        import src.automation.research_helper as research_helper
        self.assertIsNotNone(research_helper.TavilyClient)
        bad_search = ctrl.execute("web_search", {"query": ""})
        self.assertFalse(bad_search["ok"])
        bad_fetch = ctrl.execute("fetch_webpage", {"url": "bad-url"})
        self.assertFalse(bad_fetch["ok"])

        stopped = []
        ctrl_stop = PcController(
            should_send_screenshots=lambda: False,
            send_video_frame=lambda b64: None,
            on_stop_session=lambda farewell: stopped.append(farewell),
        )
        stop_res = ctrl_stop.execute("stop_voice_session", {"farewell": True})
        self.assertTrue(stop_res["ok"])
        self.assertEqual(stopped, [True])

    def test_env_file_overrides_settings(self):
        with tempfile.TemporaryDirectory() as tmp:
            env_path = os.path.join(tmp, ".env")
            with open(env_path, "w", encoding="utf-8") as f:
                f.write(
                    "# comment\n"
                    'GEMINI_API_KEY="gem-test-123"\n'
                    "INCEPTION_API_KEY=inc-test-456\n"
                    "TAVILY_API_KEY=tvly-test-789\n"
                    "GEMINI_MODEL=gemini-4-live\n"
                )
            s = PcSettings().with_env_overrides(env_path)
            self.assertEqual(s.api_key, "gem-test-123")
            self.assertEqual(s.inception_api_key, "inc-test-456")
            self.assertEqual(s.tavily_api_key, "tvly-test-789")
            self.assertEqual(s.model_id, "gemini-4-live")

    def test_audio_resampling_and_device_catalog(self):
        import numpy as np
        from src.voice.audio_engine import _resample_int16, list_audio_devices

        # 48kHz (480 samples = 10ms) -> 16kHz (160 samples = 10ms)
        src = (np.sin(np.linspace(0, 6.28, 480)) * 10000).astype(np.int16)
        dst = _resample_int16(src, 48000, 16000)
        self.assertEqual(len(dst), 160)
        self.assertEqual(dst.dtype, np.int16)

        # 24kHz (240 samples) -> 48kHz (480 samples)
        up = _resample_int16(dst, 24000, 48000)
        self.assertEqual(len(up), 320)

        cat = list_audio_devices()
        self.assertIn("inputs", cat)
        self.assertIn("outputs", cat)

    def test_open_app_fuzzy_and_uwp_matching(self):
        from unittest.mock import patch
        ctrl = PcController(lambda: False, lambda _: None)
        ctrl._start_apps_cache = [("Claude", "AnthropicPBC.Claude_fnn82j28hfe8t!Claude")]
        ctrl._start_apps_ts = 1e12
        with patch.object(ctrl, "_collect_shortcut_apps", return_value=[]), patch("src.automation.pc_controller.subprocess.Popen") as popen_mock:
            res = ctrl.execute("open_app", {"app": "Cloud Code"})
            self.assertTrue(res["ok"], res)
            self.assertEqual(res["launched"], "Claude")
            popen_mock.assert_called_with(["explorer.exe", "shell:AppsFolder\\AnthropicPBC.Claude_fnn82j28hfe8t!Claude"])

            bad = ctrl.execute("open_app", {"app": "NonExistentAppZzz999"})
            self.assertFalse(bad["ok"])

    def test_continuous_resampler_and_stream_log_merge(self):
        import numpy as np
        from src.voice.audio_engine import ContinuousResampler
        from src.app import RosePcBackend

        # Continuous 24kHz -> 48kHz across two chunks
        r = ContinuousResampler()
        t1 = np.arange(240, dtype=np.float32)
        t2 = np.arange(240, 480, dtype=np.float32)
        c1 = (np.sin(2 * np.pi * 440 * t1 / 24000.0) * 10000).astype(np.int16)
        c2 = (np.sin(2 * np.pi * 440 * t2 / 24000.0) * 10000).astype(np.int16)
        o1 = r.process(c1, 24000, 48000)
        o2 = r.process(c2, 24000, 48000)
        self.assertEqual(len(o1), 480)
        self.assertEqual(len(o2), 480)
        # Boundary transition should be smooth (difference comparable to normal step)
        self.assertLess(abs(int(o2[0]) - int(o1[-1])), 1500)

        # Streaming transcripts merge into one entry per turn even when mid-turn chunks have finished=True
        b = RosePcBackend(http_port=18765, ws_port=18766)
        initial_count = len(b._logs)
        b._upsert_stream_log("Rose", "First sentence.", "_active_out_log_id", True, "_active_in_log_id")
        b._upsert_stream_log("Rose", "Second sentence.", "_active_out_log_id", True, "_active_in_log_id")
        self.assertEqual(len(b._logs), initial_count + 1)
        self.assertEqual(b._logs[-1]["text"], "First sentence. Second sentence.")
        b._reset_stream_logs()
        b._upsert_stream_log("Rose", "Next turn.", "_active_out_log_id", True, "_active_in_log_id")
        self.assertEqual(len(b._logs), initial_count + 2)

    def test_browser_provider_headed_real_chrome_flags(self):
        from src.automation.browser_provider import BrowserProvider, _normalize_ref
        self.assertEqual(_normalize_ref("e2"), "@e2")
        self.assertEqual(_normalize_ref("@e5"), "@e5")
        bp = BrowserProvider(profile_getter=lambda: "Default", headed_getter=lambda: True)
        flags = bp._base_flags(include_session=True)
        self.assertIn("--headed", flags)
        self.assertIn("--profile", flags)
        self.assertIn("Default", flags)
        if bp.chrome_exe:
            self.assertIn("--executable-path", flags)
            self.assertIn(bp.chrome_exe, flags)

    def test_click_screen_text_and_ocr_fallback(self):
        from unittest.mock import patch
        ctrl = PcController(lambda: False, lambda _: None)
        fake_ocr = {
            "ok": True,
            "lines": [
                {"text": "MonkyeDLuFfY 2", "cx": 180, "cy": 420},
                {"text": "Join Voice", "cx": 210, "cy": 460},
            ],
        }
        with patch.object(ctrl, "_ocr_screen_lines", return_value=fake_ocr), patch("src.automation.pc_controller.pyautogui.click") as clk:
            res = ctrl.execute("click_screen_text", {"query": "Join Voice"})
            self.assertTrue(res["ok"], res)
            self.assertEqual(res["provider"], "windows-ocr")
            clk.assert_called_with(x=210, y=460, clicks=1, button="left")

            # click_element falls back to OCR when UIA elements miss Electron text
            with patch.object(ctrl, "get_screen_state", return_value={"ok": True}):
                res2 = ctrl.execute("click_element", {"query": "MonkyeDLuFfY 2"})
                self.assertTrue(res2["ok"], res2)
                clk.assert_called_with(x=180, y=420, clicks=1, button="left")

    def test_jarvis_wake_word_detector_pipeline(self):
        import numpy as np
        from src.voice.wake_word import WakeWordDetector

        det = WakeWordDetector(threshold=0.5, mode="both")
        self.assertTrue(det.is_available())
        # Feed 1.8s of silence; pipeline runs mel -> embedding -> hey_jarvis & hey_rose cleanly
        pcm = np.zeros(16000 + 12800, dtype=np.int16).tobytes()
        res = det.feed_pcm16k(pcm)
        self.assertIsNone(res)
        self.assertIn("Hey Jarvis", det.last_scores)
        self.assertIn("Hey Rose", det.last_scores)

    def test_chrome_profile_resolution_and_switching(self):
        import json
        from unittest.mock import patch
        import src.automation.browser_provider as bp_mod
        from src.automation.browser_provider import BrowserProvider, read_chrome_local_state

        with tempfile.TemporaryDirectory() as td:
            local_state = {
                "profile": {
                    "last_used": "Profile 1",
                    "info_cache": {
                        "Default": {"name": "Your Chrome", "user_name": "main@example.com"},
                        "Profile 1": {"name": "H4-", "user_name": "h4@example.com"},
                        "Profile 2": {"name": "Bruce", "user_name": "bruce@example.com"},
                    },
                }
            }
            with open(os.path.join(td, "Local State"), "w", encoding="utf-8") as f:
                json.dump(local_state, f)

            parsed = read_chrome_local_state(td)
            self.assertEqual(parsed["mainProfile"], "Profile 1")
            self.assertEqual(len(parsed["profiles"]), 3)

            current_prof = ["auto"]
            saved_calls = []

            bp = BrowserProvider(profile_getter=lambda: current_prof[0], headed_getter=lambda: True)
            with patch.object(bp_mod, "get_chrome_user_data_dir", return_value=td):
                with patch.object(bp, "_has_real_chrome_devtools", return_value=False), patch.object(
                    bp, "_has_cdp_chrome", return_value=False
                ):
                    self.assertEqual(bp.resolve_profile("auto"), "Profile 1")
                    self.assertEqual(bp.resolve_profile("main"), "Profile 1")
                    self.assertEqual(bp.resolve_profile("H4-"), "Profile 1")
                    self.assertEqual(bp.resolve_profile("bruce@example.com"), "Profile 2")

                    flags_main = bp._base_flags(include_session=True)
                    self.assertIn("rose-chrome-profile-1", flags_main)
                    self.assertIn("--restore", flags_main)
                    self.assertIn("Profile 1", flags_main)

                    # Switching profile updates session name & closes old sessions
                    ctrl = PcController(
                        lambda: False,
                        lambda _: None,
                        browser_provider=bp,
                        on_profile_change=lambda p: (current_prof.__setitem__(0, p), saved_calls.append(p)),
                    )
                    with patch.object(bp, "close_all_sessions", return_value={"ok": True}) as mock_close:
                        res = ctrl.execute("browser_switch_profile", {"profile": "Bruce"})
                        self.assertTrue(res["ok"], res)
                        self.assertEqual(res["profile"], "Profile 2")
                        mock_close.assert_called_once()
                        self.assertEqual(saved_calls, ["Profile 2"])

                    flags_bruce = bp._base_flags(include_session=True)
                    self.assertIn("rose-chrome-profile-2", flags_bruce)
                    self.assertIn("Profile 2", flags_bruce)

                # Even if port 9222 CDP is open for Profile 1, switching to Profile 2 must not hijack Profile 2
                bp._cdp_profile = "Profile 1"
                with patch.object(bp, "_has_real_chrome_devtools", return_value=False), patch.object(
                    bp, "_has_cdp_chrome", return_value=True
                ):
                    self.assertFalse(bp._should_auto_connect("Profile 2"))
                    self.assertTrue(bp._should_auto_connect("Profile 1"))

    def test_agent_discovery_hermes_priority_and_calling(self):
        from unittest.mock import patch
        import src.automation.agent_caller as agent_caller

        fake_apps = [
            ("Antigravity IDE", "agy.app"),
            ("Claude", "claude.app"),
            ("OBS Studio", "obs.app"),
        ]

        def fake_find_cli(names, extra_paths=None):
            if "hermes" in names:
                return r"C:\Users\alone\AppData\Local\hermes\bin\hermes.exe"
            if "claude" in names:
                return r"C:\Users\alone\AppData\Roaming\npm\claude.ps1"
            if "opencode" in names:
                return r"C:\Users\alone\AppData\Roaming\npm\opencode.ps1"
            return None

        # 1. When Hermes IS installed, Research & Writing prioritizes Hermes first
        with patch.object(agent_caller, "_get_start_apps", return_value=fake_apps), patch.object(
            agent_caller, "_find_cli", side_effect=fake_find_cli
        ), patch.object(agent_caller, "_list_hermes_sessions", return_value=["sess-1"]):
            disc = agent_caller.discover_pc_agents(intent="Deep research and write summary", task_type="research")
            self.assertTrue(disc["ok"])
            self.assertTrue(disc["hermesInstalled"])
            self.assertEqual(disc["recommendedPrimary"], "hermes")
            coding_ids = [c["id"] for c in disc["codingAgents"]]
            self.assertIn("antigravity", coding_ids)
            self.assertIn("claude", coding_ids)
            self.assertIn("opencode", coding_ids)

            with patch.object(
                agent_caller,
                "_run_headless_cli",
                return_value={"ok": True, "exitCode": 0, "output": "Hermes researched report"},
            ) as mock_run:
                res = agent_caller.call_pc_agent(
                    agent="auto",
                    task_type="research",
                    prompt="Compare top open-weights LLMs",
                    session="ai-notes",
                )
                self.assertTrue(res["ok"])
                self.assertEqual(res["selectedAgent"], "hermes")
                self.assertEqual(res["mode"], "headless")
                cmd_used = mock_run.call_args[0][0]
                self.assertIn("chat", cmd_used)
                self.assertIn("--oneshot", cmd_used)
                self.assertIn("--create-if-missing", cmd_used)
                self.assertIn("Compare top open-weights LLMs", cmd_used)

        # 2. When Hermes is NOT installed, Research & Writing falls back to default research_fallback cleanly
        def no_hermes_cli(names, extra_paths=None):
            if "hermes" in names:
                return None
            return fake_find_cli(names, extra_paths)

        with patch.object(agent_caller, "_get_start_apps", return_value=fake_apps), patch.object(
            agent_caller, "_find_cli", side_effect=no_hermes_cli
        ):
            disc_no_h = agent_caller.discover_pc_agents(task_type="writing")
            self.assertFalse(disc_no_h["hermesInstalled"])
            self.assertEqual(disc_no_h["recommendedPrimary"], "builtin-research")

            res_fb = agent_caller.call_pc_agent(
                agent="auto",
                task_type="writing",
                prompt="Draft blog outline",
                research_fallback=lambda q: {"ok": True, "answer": f"Default brief for {q}"},
            )
            self.assertTrue(res_fb["ok"])
            self.assertTrue(res_fb["fallbackUsed"])
            self.assertEqual(res_fb["selectedAgent"], "builtin-research")
            self.assertIn("Draft blog outline", res_fb["result"]["answer"])

        # 3. Coding CLI (claude / opencode) via PcController tool dispatch
        with patch.object(agent_caller, "_get_start_apps", return_value=fake_apps), patch.object(
            agent_caller, "_find_cli", side_effect=fake_find_cli
        ), patch.object(
            agent_caller,
            "_run_headless_cli",
            return_value={"ok": True, "exitCode": 0, "output": "Fixed bug"},
        ) as mock_cli:
            ctrl = PcController(lambda: False, lambda _: None)
            res_claude = ctrl.execute(
                "call_pc_agent",
                {"agent": "claude", "taskType": "coding", "prompt": "Fix lint", "session": "latest"},
            )
            self.assertTrue(res_claude["ok"], res_claude)
            self.assertEqual(res_claude["selectedAgent"], "claude")
            cmd_claude = mock_cli.call_args[0][0]
            self.assertIn("-p", cmd_claude)
            self.assertIn("--continue", cmd_claude)

    def test_same_chrome_window_no_duplicate_clone(self):
        from unittest.mock import patch
        from src.automation.browser_provider import BrowserProvider

        bp = BrowserProvider(profile_getter=lambda: "Profile 1", headed_getter=lambda: True)
        bp.chrome_exe = r"C:\Program Files\Google\Chrome\Application\chrome.exe"
        with patch.object(bp, "is_cdp_attached", return_value=False), patch.object(
            bp, "_is_real_chrome_running", return_value=True
        ), patch.object(
            bp, "open_in_real_chrome", return_value={"ok": True, "profile": "Profile 1", "url": "https://chatgpt.com"}
        ) as mock_real_open, patch.object(
            bp, "_run"
        ) as mock_ab_run:
            res = bp.open_url("https://chatgpt.com")
            self.assertTrue(res["ok"], res)
            self.assertTrue(res["sameWindow"])
            self.assertEqual(res["provider"], "real-chrome-same-window")
            mock_real_open.assert_called_once_with(profile="Profile 1", url="https://chatgpt.com")
            mock_ab_run.assert_not_called()

            ctrl = PcController(lambda: False, lambda _: None, browser_provider=bp)
            with patch.object(ctrl, "_focus_chrome_window", return_value=True), patch.object(
                ctrl, "get_screen_state", return_value={"ok": True, "activeWindow": "ChatGPT - Google Chrome"}
            ), patch.object(
                ctrl, "_ocr_screen_lines", return_value={"ok": True, "lines": [{"text": "How can I help, ALONE?", "cx": 400, "cy": 300}]}
            ):
                snap = ctrl.execute("browser_get_text", {})
                self.assertTrue(snap["ok"])
                self.assertTrue(snap["sameWindow"])
                self.assertIn("ALONE", snap["text"])
                mock_ab_run.assert_not_called()


if __name__ == "__main__":
    unittest.main()
