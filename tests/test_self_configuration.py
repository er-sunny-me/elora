"""Tests for agent self-configuration tools: settings, skills, MCP plugins, persona memory, and approvals."""
import os
import tempfile
import unittest
from unittest.mock import patch

os.environ.setdefault("ROSE_DISABLE_CLICK_OVERLAY", "1")
os.environ.setdefault("ROSE_DISABLE_DESKTOP_HUD", "1")

from src.app import RosePcBackend
from src.automation.mcp_client import McpClientManager
from src.core.approval import is_destructive, needs_approval
from src.voice.gemini_live import LANGUAGE_MODES, PcSettings


class TestSelfConfigurationApproval(unittest.TestCase):
    def test_read_subactions_exempt_across_levels(self):
        for lvl in ("ask", "balanced", "full_auto", "full_access"):
            self.assertFalse(needs_approval(lvl, "get_agent_configuration", {}), lvl)
            self.assertFalse(needs_approval(lvl, "manage_skills", {"action": "list"}), lvl)
            self.assertFalse(needs_approval(lvl, "manage_skills", {"action": "get", "slug": "x"}), lvl)
            self.assertFalse(needs_approval(lvl, "manage_mcp_plugins", {"action": "templates"}), lvl)
            self.assertFalse(needs_approval(lvl, "manage_persona_memory", {"action": "read"}), lvl)

    def test_routine_and_gated_actions(self):
        self.assertFalse(needs_approval("balanced", "configure_agent_settings", {"voiceName": "Kore"}))
        self.assertTrue(needs_approval("ask", "configure_agent_settings", {"voiceName": "Kore"}))

        self.assertTrue(needs_approval("balanced", "manage_mcp_plugins", {"action": "install", "templateId": "fetch"}))
        self.assertFalse(needs_approval("full_auto", "manage_mcp_plugins", {"action": "install", "templateId": "fetch"}))

        for act, tool in (("delete", "manage_skills"), ("remove", "manage_mcp_plugins")):
            self.assertTrue(is_destructive(tool, {"action": act}))
            for lvl in ("ask", "balanced", "full_auto"):
                self.assertTrue(needs_approval(lvl, tool, {"action": act}), (tool, lvl))
            self.assertFalse(needs_approval("full_access", tool, {"action": act}))


class TestSelfConfigurationExecution(unittest.TestCase):
    def _make_backend(self, tmp_dir: str) -> RosePcBackend:
        b = RosePcBackend(http_port=0, ws_port=0)
        b.controller.approval_level = lambda: "full_access"
        b.mcp_manager = McpClientManager(config_path=os.path.join(tmp_dir, "mcp_servers.json"))
        b.controller.mcp_manager = b.mcp_manager
        return b

    def test_get_and_configure_agent_settings_allowlist(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, {"ROSE_WORKSPACE_ROOT": tmp, "ROSE_VOICE": ""}, clear=False):
                os.environ.pop("ROSE_VOICE", None)
                os.environ.pop("GEMINI_MODEL", None)
                b = self._make_backend(tmp)
                try:
                    b.save_settings(PcSettings(approval_level="full_access"))
                    cfg = b.controller.execute("get_agent_configuration", {})
                    self.assertTrue(cfg["ok"])
                    self.assertIn("Aoede", cfg["availableVoices"])
                    self.assertIn("fetch", cfg["mcp"]["templateIds"])

                    upd = b.controller.execute(
                        "configure_agent_settings",
                        {
                            "voiceName": "kore",
                            "languageMode": "english",
                            "codingModel": "codex_cli",
                            "sessionResetMode": "daily",
                        },
                    )
                    self.assertTrue(upd["ok"], upd)
                    self.assertEqual(b.settings.voice_name, "Kore")
                    self.assertEqual(b.settings.language_mode, "English")
                    self.assertEqual(b.settings.coding_model, "codex_cli")
                    self.assertEqual(b.settings.session_reset_mode, "daily")

                    # Default language mode and "auto" alias resolve to Auto (Match User)
                    self.assertEqual(PcSettings().language_mode, "Auto (Match User)")
                    self.assertEqual(LANGUAGE_MODES[0], "Auto (Match User)")
                    upd_auto = b.controller.execute("configure_agent_settings", {"languageMode": "auto"})
                    self.assertTrue(upd_auto["ok"], upd_auto)
                    self.assertEqual(b.settings.language_mode, "Auto (Match User)")

                    # Protected settings must ALWAYS be refused
                    for bad_key, bad_val in (
                        ("approval_level", "full_access"),
                        ("approvalLevel", "full_access"),
                        ("api_key", "AIzaFake"),
                        ("telegram_allowed_chat_ids", "999"),
                        ("confirm_sensitive", False),
                    ):
                        bad_res = b.controller.execute("configure_agent_settings", {bad_key: bad_val})
                        self.assertFalse(bad_res["ok"], bad_key)
                        self.assertIn("protected", bad_res["error"].lower())

                    # Invalid voice rejected cleanly
                    bad_voice = b.controller.execute("configure_agent_settings", {"voiceName": "Robot999"})
                    self.assertFalse(bad_voice["ok"])
                finally:
                    b.stop_all()

    def test_env_pinning_reported_on_configure(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, {"ROSE_WORKSPACE_ROOT": tmp, "ROSE_VOICE": "Puck"}, clear=False):
                b = self._make_backend(tmp)
                try:
                    res = b.controller.execute("configure_agent_settings", {"voiceName": "Kore"})
                    self.assertTrue(res["ok"])
                    self.assertIn("voice_name", res["envPinned"])
                    self.assertIn(".env", res["note"])
                finally:
                    b.stop_all()

    def test_manage_skills_create_match_update_delete(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, {"ROSE_WORKSPACE_ROOT": tmp}, clear=False):
                b = self._make_backend(tmp)
                try:
                    created = b.controller.execute(
                        "manage_skills",
                        {
                            "action": "create",
                            "slug": "Daily Standup",
                            "description": "Summarize git commits and prepare morning standup notes",
                            "body": "## Steps\n1. Check recent commits.\n2. Format 3-bullet standup.",
                        },
                    )
                    self.assertTrue(created["ok"], created)
                    self.assertEqual(created["slug"], "daily-standup")
                    self.assertTrue(os.path.isfile(created["path"]))

                    # Immediately searchable & matched by SkillRegistry for planner/decomposer
                    matched = b.intelligence.skills.best_match("prepare morning standup notes from git commits")
                    self.assertIsNotNone(matched)
                    self.assertEqual(matched[0].name, "daily-standup")

                    got = b.controller.execute("manage_skills", {"action": "get", "slug": "daily-standup"})
                    self.assertTrue(got["ok"])
                    self.assertIn("3-bullet standup", got["body"])

                    updated = b.controller.execute(
                        "manage_skills",
                        {
                            "action": "update",
                            "slug": "daily-standup",
                            "body": "## Updated\n1. Run git status.\n2. Write standup.",
                        },
                    )
                    self.assertTrue(updated["ok"])
                    self.assertIn("Run git status", b.intelligence.skills.get("daily-standup").body)

                    # Bundled repo skill cannot be deleted via workspace deletion
                    bundled_del = b.controller.execute(
                        "manage_skills", {"action": "delete", "slug": "compare-two-things"}
                    )
                    self.assertFalse(bundled_del["ok"])

                    deleted = b.controller.execute("manage_skills", {"action": "delete", "slug": "daily-standup"})
                    self.assertTrue(deleted["ok"])
                    self.assertIsNone(b.intelligence.skills.get("daily-standup"))
                finally:
                    b.stop_all()

    def test_manage_mcp_plugins_and_persona_memory(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, {"ROSE_WORKSPACE_ROOT": tmp}, clear=False):
                b = self._make_backend(tmp)
                try:
                    tpls = b.controller.execute("manage_mcp_plugins", {"action": "templates"})
                    self.assertTrue(tpls["ok"])
                    self.assertTrue(any(t["id"] == "fetch" for t in tpls["templates"]))

                    inst = b.controller.execute(
                        "manage_mcp_plugins",
                        {"action": "install", "templateId": "fetch", "connect": False},
                    )
                    self.assertTrue(inst["ok"], inst)
                    listed = b.controller.execute("manage_mcp_plugins", {"action": "list"})
                    self.assertTrue(any(s["id"] == "fetch" for s in listed["servers"]))

                    rem = b.controller.execute("manage_mcp_plugins", {"action": "remove", "id": "fetch"})
                    self.assertTrue(rem["ok"])

                    # Persona memory read + update
                    mem_upd = b.controller.execute(
                        "manage_persona_memory",
                        {
                            "action": "update",
                            "file": "identity",
                            "content": "# IDENTITY.md\n## Basic Info\n- Name: Sunny\n",
                        },
                    )
                    self.assertTrue(mem_upd["ok"])
                    mem_read = b.controller.execute(
                        "manage_persona_memory",
                        {"action": "read", "file": "identity"},
                    )
                    self.assertTrue(mem_read["ok"])
                    self.assertIn("Name: Sunny", mem_read["content"])
                finally:
                    b.stop_all()


if __name__ == "__main__":
    unittest.main()
