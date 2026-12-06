"""FAST vs HEAVY routing rules.

Fast work (chat, status checks, quick browser automation) must stay
with the Gemini Live supervisor / one direct agent. Heavy/long work
(coding+tests, research+writing, multi-category jobs) must be routed
to the prompt-enhanced multi-agent DAG. Explicit modes always win.
"""
import unittest

from src.voice.gemini_live import GeminiLivePcClient, PcSettings
from src.intelligence.multi_agent import (
    DecisionEngine,
    classify_task_speed,
    enhance_voice_prompt,
)


class TestClassifyTaskSpeed(unittest.TestCase):
    def test_fast_chat_and_status(self):
        for text in (
            "browser status dikhao",
            "system status batao",
            "screen dekho",
            "hello, aaj ka mausam kaisa hai",
            "volume down karo",
        ):
            self.assertEqual(classify_task_speed(text), "fast", text)

    def test_fast_browser_automation_chain(self):
        # A sequential browser chain is FAST work for the supervisor,
        # not a reason to spawn a swarm.
        self.assertEqual(
            classify_task_speed("Chrome kholo aur YouTube par search karo phir dikhao"),
            "fast",
        )

    def test_heavy_multi_category_work(self):
        for text in (
            "mera repo bug fix karke tests chalao aur report likho",
            "Research Python asyncio, fix the bug, write tests and review everything",
            "compare dono approaches, code likho aur tests se verify karo",
        ):
            self.assertEqual(classify_task_speed(text), "heavy", text)

    def test_explicit_mode_overrides_classification(self):
        self.assertEqual(classify_task_speed("browser status", "multi_agent"), "heavy")
        self.assertEqual(classify_task_speed("fix bug and test everything", "single"), "fast")


class TestDecisionRouting(unittest.TestCase):
    def test_browser_status_is_single_fast(self):
        dec = DecisionEngine().decide("browser status dikhao", requested_mode="auto")
        self.assertEqual(dec["execution_mode"], "single")
        self.assertEqual(dec["task_speed"], "fast")
        self.assertFalse(dec["prompt_enhancement"])

    def test_heavy_task_goes_multi_agent_with_enhancement(self):
        dec = DecisionEngine().decide(
            "mera repo bug fix karke tests chalao aur report likho",
            requested_mode="auto",
        )
        self.assertEqual(dec["execution_mode"], "multi_agent")
        self.assertEqual(dec["task_speed"], "heavy")
        self.assertTrue(dec["prompt_enhancement"])
        self.assertIn("coding", dec["selected_agents"])
        self.assertIn("testing", dec["selected_agents"])


class TestPromptEnhancement(unittest.TestCase):
    def test_heavy_prompt_is_enhanced_with_rules(self):
        pkg = enhance_voice_prompt(
            "mera repo bug fix karke tests chalao aur report likho", working_dir="C:/proj"
        )
        self.assertEqual(pkg["speedClass"], "heavy")
        self.assertTrue(pkg["promptEnhanced"])
        self.assertIn("Objective:", pkg["enhancedPrompt"])
        self.assertIn("Acceptance Criteria:", pkg["enhancedPrompt"])
        self.assertIn("Execution Rules:", pkg["enhancedPrompt"])
        self.assertIn("never claim unverified success", pkg["enhancedPrompt"].lower())

    def test_fast_prompt_classified_fast(self):
        pkg = enhance_voice_prompt("browser status dikhao")
        self.assertEqual(pkg["speedClass"], "fast")


class TestSupervisorPromptRules(unittest.TestCase):
    def test_gemini_live_prompt_has_fast_heavy_rules(self):
        prompt = GeminiLivePcClient()._build_system_prompt(PcSettings())
        self.assertIn("FAST vs HEAVY ROUTING", prompt)
        self.assertIn("Browser automation is FAST work", prompt)
        self.assertIn("run_multi_agent", prompt)


if __name__ == "__main__":
    unittest.main()
