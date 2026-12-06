import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from src.app import RosePcBackend, _annotate_tool_result, _extract_command_output, _format_command_preview, public_settings
from src.automation.desktop_provider import DesktopProvider
from src.automation.pc_controller import PcController, _check_unsafe_powershell
from src.voice.gemini_live import GeminiLivePcClient, PcSettings
from src.memory.memory_store import MemoryVectorStore
from src.automation.research_helper import research_brief


class AgentWorkflows(unittest.TestCase):
    def test_saved_keys_stay_out_of_ui(self):
        cfg = PcSettings(api_key="sample-g", inception_api_key="sample-i", tavily_api_key="sample-t")
        self.assertNotIn("sample-", str(public_settings(cfg)))

    def test_reminder_only_records_result_without_launching(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = MemoryVectorStore(os.path.join(tmp, "db"))
            job = store.create_cron_job("Open", "Open", "once", "1m", False, "open_app", "Demo")
            backend = Mock(memory_store=store)
            RosePcBackend._on_cron_triggered(backend, store.list_cron_jobs()[0])
            backend.controller.execute.assert_not_called()
            backend.live_client.send_text_prompt_threadsafe.assert_not_called()
            self.assertEqual(store.list_cron_jobs()[0]["lastOutcome"], "Reminder triggered")
            self.assertTrue(store.delete_cron_job(job["id"]))

    def test_mercury_stop_discards_queued_work(self):
        with tempfile.TemporaryDirectory() as tmp, patch("src.app.MemoryVectorStore", return_value=MemoryVectorStore(os.path.join(tmp, "db"))), patch.object(RosePcBackend, "_load_settings", return_value=PcSettings(inception_api_key="test")), patch.object(RosePcBackend, "_refresh_env_settings"):
            backend = RosePcBackend()
            entered, release = threading.Event(), threading.Event()
            def task(**kwargs):
                entered.set()
                release.wait(3)
                return "done"
            backend.inception_client.run_task = Mock(side_effect=task)
            self.assertTrue(backend.send_text("first")["ok"])
            self.assertTrue(entered.wait(2))
            self.assertEqual(backend.send_text("second")["queued"], 1)
            third = backend.send_text("third")
            self.assertTrue(backend.cancel_queued_task(third["id"])["ok"])
            self.assertFalse(backend.cancel_queued_task(third["id"])["ok"])
            self.assertTrue(backend.stop_session()["stopping"])
            release.set()
            deadline = time.monotonic() + 3
            while backend.state != "idle" and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertEqual(backend.state, "idle")
            self.assertEqual(backend.inception_client.run_task.call_count, 1)
            self.assertEqual(backend._text_history, [])
            self.assertEqual([t["state"] for t in backend.memory_store.list_tasks()], ["cancelled"] * 3)

    def test_task_history_preserves_evidence_and_marks_interruption(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "db")
            store = MemoryVectorStore(path)
            first = store.create_task("Write a test note")
            store.add_task_step(first, "write_file", "verified")
            store.update_task(first, "answered", "Saved")
            second = store.create_task("Waiting task")
            reopened = MemoryVectorStore(path)
            reopened.interrupt_unfinished_tasks()
            latest, earlier = reopened.list_tasks()
            self.assertEqual((latest["id"], latest["state"]), (second, "interrupted"))
            self.assertEqual(earlier["steps"], [{"tool": "write_file", "outcome": "verified"}])
            active = reopened.create_task("Keep this")
            reopened.clear_finished_tasks()
            self.assertEqual([r["id"] for r in reopened.list_tasks()], [active])

    def test_brief_deduplicates_sources_and_reports_missing_evidence(self):
        def search(q, **kwargs):
            return {"results": [] if q == "missing" else [{"url": "https://example.com/a#" + q}]}
        with patch("src.automation.research_helper.web_search", side_effect=search):
            result = research_brief(["a", "b", "missing"])
        self.assertTrue(result["partial"])
        self.assertEqual([x["sourceIds"] for x in result["findings"]], [[1], [1], []])

    def test_context_excludes_unrelated_local_memory(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = MemoryVectorStore(os.path.join(tmp, "db"))
            store.save_memory("espresso grinder")
            store.save_memory("violet wallpaper")
            context = store.build_context_snapshot("espresso")
            self.assertIn("espresso grinder", context)
            self.assertNotIn("violet wallpaper", context)

    @unittest.skipUnless(DesktopProvider().executable.is_file(), "optional Windows provider")
    def test_desktop_reference_changes_owned_fixture(self):
        # Only inspect our test window. Put it outside the work area.
        script = """
Add-Type -AssemblyName System.Windows.Forms
$form = New-Object Windows.Forms.Form
$form.Text = 'Rose provider fixture'
$form.ShowInTaskbar = $false
$form.StartPosition = 'Manual'
$form.Location = New-Object Drawing.Point(-8000,-8000)
$button = New-Object Windows.Forms.Button
$button.Text = 'Before'
$button.Add_Click({ $button.Text = 'After' })
$form.Controls.Add($button)
$form.Add_Shown({ [Console]::WriteLine($form.Handle.ToInt64()); [Console]::Out.Flush() })
[Windows.Forms.Application]::Run($form)
"""
        with subprocess.Popen(["powershell", "-NoProfile", "-STA", "-Command", script],
                              stdout=subprocess.PIPE, text=True, creationflags=subprocess.CREATE_NO_WINDOW) as proc:
            try:
                hwnd = int(proc.stdout.readline())
                ctrl = PcController(lambda: False, lambda _: None)
                with patch("src.automation.pc_controller.user32.GetForegroundWindow", return_value=hwnd), patch.object(ctrl, "list_open_windows", return_value=[]):
                    state = ctrl.execute("get_screen_state", {"includeScreenshot": False})
                    self.assertEqual(state["provider"], "agent-desktop")
                    ref = next(item["id"] for item in state["elements"] if item["name"] == "Before")
                    result = ctrl.execute("click_element", {"elementId": ref, "expectedControlName": "After"})
                    self.assertTrue(result["verified"], result)
            finally:
                proc.terminate()

    def test_cron_toggle_and_hotkey_owner_selection(self):
        with tempfile.TemporaryDirectory() as tmp, patch("src.app.MemoryVectorStore", return_value=MemoryVectorStore(os.path.join(tmp, "db"))), patch.object(RosePcBackend, "_load_settings", return_value=PcSettings(api_key="test-key")), patch.object(RosePcBackend, "_refresh_env_settings"):
            backend = RosePcBackend()
            job = backend.memory_store.create_cron_job("Mute", "Mute", "once", "5m", True, "control_volume", "mute")
            self.assertTrue(backend.memory_store.toggle_cron_job(job["id"], False))
            self.assertEqual(backend.memory_store.list_cron_jobs()[0]["enabled"], 0)
            self.assertTrue(backend.memory_store.toggle_cron_job(job["id"], True))
            self.assertEqual(backend.memory_store.list_cron_jobs()[0]["enabled"], 1)

            backend.controller.execute = Mock(return_value={"ok": True})
            RosePcBackend._on_cron_triggered(backend, backend.memory_store.list_cron_jobs()[0])
            backend.controller.execute.assert_called_with("control_volume", {"action": "mute"})

            ws1, ws2 = Mock(id="tab-1"), Mock(id="tab-2")
            backend._ws_clients.update([ws1, ws2])
            with patch.object(backend.live_client, "run_session", return_value=None), patch("src.app.asyncio.run"):
                res = backend.start_session(None)
                self.assertTrue(res["ok"])
                self.assertIn(backend._audio_owner, (ws1, ws2))
                if backend._session_thread:
                    backend._session_thread.join(timeout=2)
                backend.stop_session()

    def test_command_tracking_and_secret_redaction(self):
        # Secret args and write/fill text payloads must never leak into web command previews
        self.assertEqual(_format_command_preview("run_powershell", {"command": "Get-Process | Select -First 3"}), "Get-Process | Select -First 3")
        vault_preview = _format_command_preview("vault_blind_autofill", {"siteOrUrl": "github.com", "password": "top-secret-password"})
        self.assertIn("github.com", vault_preview)
        self.assertNotIn("top-secret-password", vault_preview)
        type_preview = _format_command_preview("type_text", {"text": "my-secret-pass", "pressEnter": True})
        self.assertNotIn("my-secret-pass", type_preview)

        backend = RosePcBackend.__new__(RosePcBackend)
        backend._lock = threading.RLock()
        backend._ws_loop = None
        backend._ws_clients = set()
        backend._logs = __import__("collections").deque(maxlen=50)
        backend._log_seq = 0
        backend.workspace_info = None
        backend.controller = Mock()
        backend.controller.execute.return_value = {
            "ok": True,
            "exitCode": 0,
            "stdout": "hello from powershell\n",
            "stderr": "",
        }
        broadcasts = []
        backend._broadcast = lambda payload: broadcasts.append(payload)
        backend._ws_loop = Mock(is_closed=lambda: False)

        res, cmd_preview, duration_ms, stdout, stderr, exit_code = backend._run_tracked_tool(
            "Mercury", "run_powershell", {"command": "echo hello"}
        )
        self.assertTrue(res["ok"])
        self.assertEqual(cmd_preview, "echo hello")
        self.assertEqual(exit_code, 0)
        self.assertIn("hello from powershell", stdout)
        self.assertEqual(stderr, "")
        self.assertGreaterEqual(duration_ms, 0)
        self.assertEqual(len(backend._commands), 1)
        self.assertEqual(backend._commands[0]["status"], "ok")
        self.assertEqual(backend._commands[0]["source"], "Mercury")
        self.assertTrue(any(b.get("type") == "command" and b["command"]["status"] == "ok" for b in broadcasts))

        backend.clear_commands()
        self.assertEqual(len(backend._commands), 0)
        self.assertTrue(any(b.get("type") == "commands_cleared" for b in broadcasts))

    def test_task_step_records_command_and_output(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            store = MemoryVectorStore(os.path.join(tmp, "db"))
            tid = store.create_task("Check disk")
            store.add_task_step(
                tid,
                "run_powershell",
                "returned",
                command="Get-PSDrive C",
                output="Free 120GB",
                exit_code=0,
                duration_ms=45,
            )
            tasks = store.list_tasks()
            self.assertEqual(len(tasks), 1)
            step = tasks[0]["steps"][0]
            self.assertEqual(step["tool"], "run_powershell")
            self.assertEqual(step["command"], "Get-PSDrive C")
            self.assertEqual(step["output"], "Free 120GB")
            self.assertEqual(step["exitCode"], 0)
            self.assertEqual(step["durationMs"], 45)

    def test_powershell_guards_block_blind_recurse_and_guessed_hermes_npm(self):
        # Exact failure modes from live log must fail fast without hanging 90s
        err_rec = _check_unsafe_powershell('Get-ChildItem -Path "$env:LOCALAPPDATA\\hermes" -Recurse')
        self.assertIsNotNone(err_rec)
        self.assertIn("-Depth 2", err_rec)

        err_npm = _check_unsafe_powershell("npm install -g @hermes/cli")
        self.assertIsNotNone(err_npm)
        self.assertIn("not an npm package", err_npm.lower())

        # Shallow targeted queries pass
        self.assertIsNone(_check_unsafe_powershell('Get-ChildItem -Path "$env:LOCALAPPDATA\\hermes" -Depth 2'))
        self.assertIsNone(_check_unsafe_powershell('Test-Path "$env:LOCALAPPDATA\\hermes\\bin\\hermes.exe"'))

        ctrl = PcController(lambda: False, lambda _: None)
        res = ctrl.execute("run_powershell", {"command": 'Get-ChildItem -Path "$env:LOCALAPPDATA\\hermes" -Recurse'})
        self.assertFalse(res["ok"])
        self.assertTrue(res["blocked"])

    def test_tool_result_annotations_prevent_false_completion_claims(self):
        failed = _annotate_tool_result("run_powershell", {"command": "npm install x"}, {"ok": False, "exitCode": 1})
        self.assertFalse(failed["actionCompleted"])
        self.assertTrue(failed["doNotClaimDone"])

        unverified_app = _annotate_tool_result("open_app", {"app": "Chrome"}, {"ok": True, "verified": False})
        self.assertTrue(unverified_app["verificationRequired"])
        self.assertTrue(unverified_app["doNotClaimDone"])

        mut_ps = _annotate_tool_result("run_powershell", {"command": "pip install foo"}, {"ok": True, "exitCode": 0})
        self.assertTrue(mut_ps["verificationRequired"])
        self.assertIn("verificationHint", mut_ps)

        readonly_ps = _annotate_tool_result("run_powershell", {"command": "Test-Path C:\\foo"}, {"ok": True, "exitCode": 0})
        self.assertNotIn("verificationRequired", readonly_ps)

    def test_prompts_enforce_gather_plan_verify_and_honesty(self):
        prompt = GeminiLivePcClient()._build_system_prompt(PcSettings())
        self.assertIn("GATHER INFO FIRST", prompt)
        self.assertIn("PLAN BEFORE CHANGING ANYTHING", prompt)
        self.assertIn("VERIFY EVERY CHANGE", prompt)
        self.assertIn("ZERO HALLUCINATION", prompt)

    def test_extract_command_output_explains_non_shell_tools(self):
        out_b, _, _, sum_b = _extract_command_output(
            "browser_open",
            {"ok": True, "url": "https://example.com", "title": "Example", "mode": "chrome"},
        )
        self.assertIn("https://example.com", out_b)
        self.assertIn("Example", sum_b)

        out_s, _, _, sum_s = _extract_command_output(
            "get_screen_state",
            {"ok": True, "activeWindow": "Chrome", "screenWidth": 1920, "screenHeight": 1080, "elements": [{"id": "e1", "type": "Button", "name": "OK"}]},
        )
        self.assertIn("Chrome", out_s)
        self.assertIn("1920x1080", out_s)
        self.assertIn("Chrome", sum_s)

        out_a, _, _, sum_a = _extract_command_output(
            "open_app",
            {"ok": True, "launched": "notepad.exe", "verified": True, "observedWindow": "Untitled - Notepad"},
        )
        self.assertIn("notepad.exe", out_a)
        self.assertIn("Notepad", sum_a)

    def test_powershell_live_streaming_and_nonzero_exit(self):
        chunks = []
        ctrl = PcController(
            lambda: False,
            lambda _: None,
            on_command_stream=lambda out, err: chunks.append(out),
            visible_shell=False,
        )
        res = ctrl.execute("run_powershell", {"command": "Write-Output 'line1'; Write-Output 'line2'"})
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["exitCode"], 0)
        self.assertIn("line1", res["stdout"])
        self.assertIn("line2", res["stdout"])
        self.assertTrue(len(chunks) >= 1)

        fail = ctrl.execute("run_powershell", {"command": "Write-Output 'oops'; exit 7"})
        self.assertFalse(fail["ok"])
        self.assertEqual(fail["exitCode"], 7)
        self.assertIn("oops", fail["stdout"])

    def test_persistent_powershell_reuses_same_session_and_background_status(self):
        events = []
        ctrl = PcController(
            lambda: False,
            lambda _: None,
            on_background_ps_event=lambda cid, etype, payload: events.append((cid, etype, payload)),
            active_cmd_id_getter=lambda: 99,
            visible_shell=False,
        )
        try:
            # First background=False call with persistent session="test_persist" (forced via explicit background=False + session)
            # Wait: persistent session triggers when visible=True OR background is explicitly True/False?
            # Let's exercise visible_shell=True? No, visible_shell=True pops a console window during headless tests!
            # Instead call _run_powershell_persistent directly with visible=False so no GUI window flashes in tests.
            r1 = ctrl._run_powershell_persistent(
                "$env:ROSE_PERSIST_VAR='kept_42'; Set-Location $env:TEMP; Write-Output $PWD.Path; exit 7",
                session_name="t_reuse",
                idle_timeout_sec=30,
                visible=False,
                is_long=False,
                background=False,
                cmd_id=10,
            )
            self.assertFalse(r1["ok"])
            self.assertEqual(r1["exitCode"], 7)
            self.assertEqual(r1["session"], "t_reuse")

            # Follow-up command on the SAME persistent host still runs after exit 7 AND remembers env & PWD
            r2 = ctrl._run_powershell_persistent(
                "Write-Output \"VAR=$($env:ROSE_PERSIST_VAR)\"; Write-Output \"PWD=$($PWD.Path)\"",
                session_name="t_reuse",
                idle_timeout_sec=30,
                visible=False,
                is_long=False,
                background=False,
                cmd_id=11,
            )
            self.assertTrue(r2["ok"], r2)
            self.assertEqual(r2["exitCode"], 0)
            self.assertIn("VAR=kept_42", r2["stdout"])

            # Background command detaches cleanly without killing, supports status, guards busy terminal, and finishes via wait
            bg = ctrl.execute(
                "run_powershell",
                {
                    "command": "Write-Output 'step1'; Start-Sleep -Seconds 9; Write-Output 'step2_done'",
                    "session": "t_bg",
                    "background": True,
                },
            )
            self.assertTrue(bg.get("ok"), bg)
            self.assertTrue(bg.get("runningInBackground"), bg)
            self.assertIs(bg.get("verified"), False)
            job_id = bg["jobId"]

            # Same busy terminal refuses collision instead of killing the active job
            busy = ctrl.execute("run_powershell", {"command": "Write-Output 'collision'", "session": "t_bg", "background": False})
            self.assertFalse(busy["ok"])
            self.assertTrue(busy.get("terminalBusy"), busy)

            # Status check returns live progress without spawning a new terminal.
            # Background output streams asynchronously, so poll briefly for
            # step1 instead of assuming it has already flushed (flaky race
            # under full-suite load: status read before the reader thread ran).
            st = {}
            for _ in range(50):
                st = ctrl.execute("run_powershell", {"action": "status", "session": "t_bg", "jobId": job_id})
                if "step1" in st.get("stdout", ""):
                    break
                time.sleep(0.1)
            self.assertIn("step1", st.get("stdout", ""))
            self.assertTrue(st.get("running"))

            # Wait completes cleanly
            done = ctrl.execute("run_powershell", {"action": "wait", "session": "t_bg", "jobId": job_id, "timeoutSec": 20})
            self.assertTrue(done["ok"], done)
            self.assertEqual(done["exitCode"], 0)
            self.assertIn("step2_done", done["stdout"])
        finally:
            ctrl.close()

    def test_running_in_background_annotation_prevents_premature_claim(self):
        ann = _annotate_tool_result(
            "run_powershell",
            {"command": "irm https://example.com/install.ps1 | iex"},
            {"ok": True, "runningInBackground": True, "jobId": "ps_0001"},
        )
        self.assertIs(ann["verified"], False)
        self.assertIs(ann["actionCompleted"], False)
        self.assertTrue(ann["doNotClaimDone"])
        self.assertIn("STILL RUNNING", ann["verificationNote"])

        prompt = GeminiLivePcClient()._build_system_prompt(PcSettings())
        self.assertIn("REUSE ONE PERSISTENT TERMINAL", prompt)
        self.assertIn("runningInBackground: true", prompt)
