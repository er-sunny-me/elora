import sys
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.intelligence.multi_agent import MultiAgentConfig, MultiAgentCoordinator
from src.automation.pc_controller import PC_TOOL_DECLARATIONS


class TestProviderBattle(unittest.TestCase):
    def test_tool_schema_exposes_contenders_parameter(self):
        schema = next(d for d in PC_TOOL_DECLARATIONS if d["name"] == "run_multi_agent")
        props = schema["parameters"]["properties"]
        self.assertIn("contenders", props)
        self.assertEqual(props["contenders"]["type"], "ARRAY")

    def test_provider_battle_races_in_parallel_and_crowns_winner(self):
        orch = Mock()
        active = [0]
        peak = [0]
        lock = threading.Lock()

        def fake_run_subtask(purpose, prompt_text, local_fallback, **kwargs):
            provider = kwargs.get("preferred_provider") or "gemini_flash"
            with lock:
                active[0] += 1
                peak[0] = max(peak[0], active[0])
            try:
                if provider in ("codex_cli", "openrouter", "mercury"):
                    time.sleep(0.12)
                    return {
                        "ok": True,
                        "provider": provider,
                        "result": {"text": f"Solution from {provider}"},
                    }
                return {
                    "ok": True,
                    "provider": provider,
                    "result": {
                        "text": '{"winnerTaskId": "battle_2", "winnerProvider": "openrouter", "summary": "openrouter produced clearest answer."}'
                    },
                }
            finally:
                with lock:
                    active[0] -= 1

        orch.list_available_providers.return_value = {
            "codex_cli": True,
            "openrouter": True,
            "mercury": True,
            "gemini_flash": True,
        }
        orch.choose_model.return_value = ("gemini_flash", "free tier")
        orch.run_subtask.side_effect = fake_run_subtask

        coord = MultiAgentCoordinator(
            config=MultiAgentConfig(free_only=False, max_concurrent_agents=4, max_concurrent_tasks=4),
            orchestrator=orch,
        )
        res = coord.run(
            "Write a retry helper in Python",
            mode="multi_model",
            contenders=["codex_cli", "openrouter", "mercury"],
        )

        self.assertEqual(res["status"], "COMPLETED")
        self.assertEqual(res["mode"], "multi_model")
        self.assertGreaterEqual(peak[0], 2)
        battle = res["result"].get("battle")
        self.assertIsNotNone(battle)
        self.assertEqual(battle["winnerTaskId"], "battle_2")
        self.assertEqual(battle["winnerProvider"], "openrouter")

    def test_provider_battle_judge_survives_single_contender_failure(self):
        orch = Mock()

        def fake_run_subtask(purpose, prompt_text, local_fallback, **kwargs):
            provider = kwargs.get("preferred_provider") or "gemini_flash"
            if provider == "codex_cli":
                raise RuntimeError("simulated codex timeout")
            if provider == "mercury":
                return {"ok": True, "provider": "mercury", "result": {"text": "Working mercury response"}}
            return {
                "ok": True,
                "provider": provider,
                "result": {
                    "text": '{"winnerTaskId": "battle_2", "winnerProvider": "mercury", "summary": "mercury succeeded reliably."}'
                },
            }

        orch.list_available_providers.return_value = {
            "codex_cli": True,
            "mercury": True,
            "gemini_flash": True,
        }
        orch.choose_model.return_value = ("gemini_flash", "free tier")
        orch.run_subtask.side_effect = fake_run_subtask

        coord = MultiAgentCoordinator(
            config=MultiAgentConfig(free_only=False, max_retries_per_task=0, task_verification=False),
            orchestrator=orch,
        )
        res = coord.run(
            "Compare error handling styles",
            mode="multi_model",
            contenders=["codex_cli", "mercury"],
        )

        self.assertEqual(res["status"], "PARTIAL")
        judge_task = next(t for t in res["tasks"] if t["taskId"] == "judge")
        self.assertEqual(judge_task["status"], "COMPLETED")
        self.assertEqual(res["result"]["battle"]["winnerProvider"], "mercury")


if __name__ == "__main__":
    unittest.main()
