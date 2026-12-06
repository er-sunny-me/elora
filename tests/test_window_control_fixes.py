"""Window-control fixes: lenient subprocess JSON, ms-settings URIs,
honest click verification, and local CLI providers (OpenCode/Codex).

Regression source: live session transcript where click_screen_text died
on "Invalid control character", open_app rejected 'ms-settings:system',
and the agent claimed clicks succeeded when nothing had changed.
"""
import json
import os
import unittest
from unittest.mock import Mock, patch

import src.automation.agent_caller as agent_caller
from src.app import _annotate_tool_result
from src.intelligence.multi_agent import DEFAULT_MODEL_REGISTRY, ModelManager
from src.intelligence.orchestrator import IntelligenceModelOrchestrator
from src.automation.pc_controller import PcController, _loads_json_lenient


def _ctrl():
    ctrl = PcController(lambda: False, lambda _: None)
    ctrl.ui_sleep_fn = Mock()
    return ctrl


class TestLenientJson(unittest.TestCase):
    def test_control_characters_inside_strings_parse(self):
        # PowerShell ConvertTo-Json can emit a literal tab/newline inside a
        # string value; strict json.loads rejects it at the control char.
        raw = '[{"text": "Settings\tSystem\nDisplay", "cx": 340, "cy": 200}]'
        parsed = _loads_json_lenient(raw)
        self.assertEqual(parsed[0]["cx"], 340)
        self.assertIn("System", parsed[0]["text"])

    def test_normal_json_still_parses(self):
        self.assertEqual(_loads_json_lenient('{"ok": true}'), {"ok": True})


class TestMsSettingsUri(unittest.TestCase):
    def test_open_app_ms_settings_system_launches_uri(self):
        ctrl = _ctrl()
        with patch.object(ctrl, "_safe_list_windows", return_value=[]), \
                patch.object(ctrl, "_verify_app_window", return_value={"verified": True}), \
                patch.object(ctrl, "_push_screen_frame"), \
                patch("src.automation.pc_controller.os.startfile") as startfile:
            res = ctrl._open_app("ms-settings:system")
        self.assertTrue(res["ok"], res)
        startfile.assert_called_once_with("ms-settings:system")

    def test_open_app_display_settings_alias(self):
        ctrl = _ctrl()
        with patch.object(ctrl, "_safe_list_windows", return_value=[]), \
                patch.object(ctrl, "_verify_app_window", return_value={"verified": True}), \
                patch.object(ctrl, "_push_screen_frame"), \
                patch("src.automation.pc_controller.os.startfile") as startfile:
            res = ctrl._open_app("display settings")
        self.assertTrue(res["ok"], res)
        startfile.assert_called_once_with("ms-settings:display")


class TestClickVerification(unittest.TestCase):
    def test_click_coordinates_unverified_when_nothing_changes(self):
        ctrl = _ctrl()
        with patch.object(ctrl, "get_active_window_title", return_value="Settings"), \
                patch.object(ctrl, "list_open_windows", return_value=[{"hwnd": 1, "title": "Settings"}]), \
                patch("src.automation.pc_controller.pyautogui.click"):
            res = ctrl.execute("click_coordinates", {"x": 340, "y": 200})
        self.assertTrue(res["ok"], res)
        self.assertFalse(res["verified"], res)

    def test_annotation_blocks_done_claim_for_unverified_click(self):
        ann = _annotate_tool_result(
            "click_coordinates", {"x": 1, "y": 2}, {"ok": True, "verified": False}
        )
        self.assertTrue(ann["doNotClaimDone"])
        self.assertTrue(ann.get("verificationRequired"))

    def test_click_screen_text_unverified_when_screen_unchanged(self):
        ctrl = _ctrl()
        ocr = {"ok": True, "lines": [{"text": "Join Voice", "cx": 210, "cy": 460}]}
        with patch.object(ctrl, "_ocr_screen_lines", return_value=ocr), \
                patch("src.automation.pc_controller.pyautogui.click"):
            res = ctrl.execute("click_screen_text", {"query": "Join Voice"})
        self.assertTrue(res["ok"], res)
        self.assertFalse(res["verified"], res)
        self.assertFalse(res["screenChanged"], res)


class _FakeMatrixOrchestrator:
    def __init__(self, avail):
        self._avail = avail

    def get_routing_matrix(self):
        return {"availableProviders": dict(self._avail)}

    def _get_keys(self):
        return {"judge_model": "auto"}


class TestCliProviders(unittest.TestCase):
    def test_cli_models_registered_local_pricing(self):
        for key in ("opencode_cli", "codex_cli"):
            spec = DEFAULT_MODEL_REGISTRY[key]
            self.assertEqual(spec["pricing"], "local")
            self.assertIn("judge", spec["roles"])

    def test_judge_uses_codex_cli_when_no_api_keys(self):
        fake = _FakeMatrixOrchestrator({
            "openrouter": False, "opencode": False, "openai": False,
            "opencode_cli": False, "codex_cli": True,
        })
        env = {"OPENROUTER_API_KEY": "", "OPENAI_API_KEY": "", "OPENCODE_API_KEY": ""}
        with patch.dict(os.environ, env):
            chosen = ModelManager(fake).select_model("judge", free_only=True)
        self.assertEqual(chosen["key"], "codex_cli")

    def test_routing_matrix_reports_cli_availability(self):
        disc = {
            "hermesInstalled": False,
            "allDetected": [
                {"id": "codex", "cliPath": "C:/tools/codex.exe"},
                {"id": "opencode", "cliPath": None},
            ],
        }
        orch = IntelligenceModelOrchestrator()
        with patch("src.intelligence.orchestrator.agent_caller.discover_pc_agents", return_value=disc):
            avail = orch.get_routing_matrix()["availableProviders"]
        self.assertTrue(avail["codex_cli"])
        self.assertFalse(avail["opencode_cli"])

    def test_codex_catalog_entry(self):
        spec = agent_caller.resolve_agent_spec("codex")
        self.assertIsNotNone(spec)
        self.assertEqual(spec["id"], "codex")
        self.assertTrue(spec["headless"])

    def test_codex_headless_call_uses_output_file(self):
        captured = {}

        def fake_run(cmd, working_dir="", timeout=120):
            captured["cmd"] = cmd
            captured["timeout"] = timeout
            idx = cmd.index("-o")
            with open(cmd[idx + 1], "w", encoding="utf-8") as f:
                f.write("PASS: judged ok")
            return {"ok": True, "exitCode": 0, "output": "noise", "stderr": ""}

        discovery = {
            "taskType": "coding",
            "allDetected": [{"id": "codex", "cliPath": "codex", "appName": None}],
            "hermesInstalled": False,
        }
        with patch.object(agent_caller, "discover_pc_agents", return_value=discovery), \
                patch.object(agent_caller, "_run_headless_cli", fake_run):
            res = agent_caller.call_pc_agent(agent="codex", task_type="coding", prompt="judge this")
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["output"], "PASS: judged ok")
        self.assertEqual(captured["cmd"][:2], ["codex", "exec"])
        self.assertEqual(captured["timeout"], 300)


if __name__ == "__main__":
    unittest.main()
