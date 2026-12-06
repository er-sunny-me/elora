"""Judge external providers: OpenRouter / OpenCode / OpenAI (GPT auth).

Judge must prefer a strong authed GPT-class model over the weak
gemini_flash/local_heuristic fallback, an LLM FAIL must block the run,
and a PASS must never override deterministically failed steps.
"""
import json
import os
import types
import unittest
import urllib.request
from unittest.mock import patch

from src.intelligence.multi_agent import (
    DEFAULT_MODEL_REGISTRY,
    ModelManager,
    MultiAgentConfig,
    MultiAgentCoordinator,
    PolicyEngine,
)
from src.intelligence.orchestrator import IntelligenceModelOrchestrator


def _settings(**kw):
    base = dict(
        api_key="", inception_api_key="", inception_model_id="mercury-3",
        use_inception_for_non_voice=True,
        openrouter_api_key="", openai_api_key="", opencode_api_key="",
        judge_model="auto",
        openrouter_model="openai/gpt-5-mini", openai_model="gpt-5-mini",
        opencode_model="gpt-5-codex",
    )
    base.update(kw)
    return types.SimpleNamespace(**base)


class _FakeOrchestrator:
    """Minimal orchestrator stub: routing-matrix availability + keys."""

    def __init__(self, avail=None, keys=None):
        self._avail = avail or {}
        self._keys = keys or {}

    def get_routing_matrix(self):
        return {"availableProviders": dict(self._avail)}

    def _get_keys(self):
        return dict(self._keys)


def _clean_env():
    return {
        "OPENROUTER_API_KEY": "", "OPENAI_API_KEY": "", "OPENCODE_API_KEY": "",
        "ELORA_JUDGE_MODEL": "", "ELORA_OPENROUTER_MODEL": "",
        "ELORA_OPENAI_MODEL": "", "ELORA_OPENCODE_MODEL": "",
    }


class TestJudgeRegistryAndPolicy(unittest.TestCase):
    def test_external_providers_registered_for_judge(self):
        for key in ("openrouter", "opencode", "openai"):
            spec = DEFAULT_MODEL_REGISTRY[key]
            self.assertIn("judge", spec["roles"], key)
            self.assertEqual(spec["provider"], key)
            self.assertEqual(spec["pricing"], "unknown")

    def test_policy_allows_authed_external_but_blocks_other_paid(self):
        policy = PolicyEngine(MultiAgentConfig(free_only=True))
        policy.check_model_allowed(DEFAULT_MODEL_REGISTRY["openrouter"])  # no raise
        with self.assertRaises(PermissionError):
            policy.check_model_allowed(
                {"modelId": "gpt-paid", "pricing": "paid", "provider": "other"}
            )


class TestJudgeModelSelection(unittest.TestCase):
    def test_judge_picks_openrouter_when_authed_even_free_only(self):
        fake = _FakeOrchestrator(avail={"openrouter": True, "opencode": False, "openai": False})
        with patch.dict(os.environ, _clean_env()):
            chosen = ModelManager(fake).select_model("judge", free_only=True)
        self.assertEqual(chosen["key"], "openrouter")
        self.assertEqual(chosen["modelId"], "openai/gpt-5-mini")

    def test_judge_env_model_override(self):
        fake = _FakeOrchestrator(avail={"openrouter": True})
        env = _clean_env(); env["ELORA_OPENROUTER_MODEL"] = "openai/gpt-5"
        with patch.dict(os.environ, env):
            chosen = ModelManager(fake).select_model("judge", free_only=True)
        self.assertEqual(chosen["modelId"], "openai/gpt-5")

    def test_judge_forced_provider_wins(self):
        fake = _FakeOrchestrator(
            avail={"openrouter": True, "opencode": True, "openai": True},
            keys={"judge_model": "openai"},
        )
        with patch.dict(os.environ, _clean_env()):
            chosen = ModelManager(fake).select_model("judge", free_only=True)
        self.assertEqual(chosen["key"], "openai")

    def test_judge_falls_back_to_gemini_then_local(self):
        with patch.dict(os.environ, _clean_env()):
            mm = ModelManager(_FakeOrchestrator(avail={}))
            self.assertEqual(mm.select_model("judge", free_only=True)["key"], "gemini_flash")
            mm2 = ModelManager(_FakeOrchestrator(avail={"gemini": False}))
            self.assertEqual(mm2.select_model("judge", free_only=True)["key"], "local_heuristic")


class _FakeResponse:
    def __init__(self, payload):
        self._payload = payload

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self):
        return json.dumps(self._payload).encode("utf-8")


class TestOpenAICompatibleCall(unittest.TestCase):
    def test_openrouter_call_sends_auth_and_model(self):
        orch = IntelligenceModelOrchestrator(
            settings_getter=lambda: _settings(openrouter_api_key="rk-test")
        )
        captured = {}

        def fake_urlopen(req, timeout=None):
            captured["url"] = req.full_url
            captured["auth"] = req.headers.get("Authorization")
            captured["body"] = json.loads(req.data.decode("utf-8"))
            return _FakeResponse({"choices": [{"message": {"content": "PASS: verified"}}]})

        with patch.object(urllib.request, "urlopen", fake_urlopen):
            out = orch._call_openai_compatible("openrouter", "sys", "judge this")
        self.assertEqual(out, "PASS: verified")
        self.assertIn("openrouter.ai", captured["url"])
        self.assertEqual(captured["auth"], "Bearer rk-test")
        self.assertEqual(captured["body"]["model"], "openai/gpt-5-mini")

    def test_no_key_returns_none_without_network(self):
        orch = IntelligenceModelOrchestrator(settings_getter=lambda: _settings())
        with patch.dict(os.environ, _clean_env()):
            with patch.object(urllib.request, "urlopen", side_effect=AssertionError("must not call")):
                self.assertIsNone(orch._call_openai_compatible("openai", "s", "u"))

    def test_routing_matrix_reports_external_availability(self):
        orch = IntelligenceModelOrchestrator(
            settings_getter=lambda: _settings(openai_api_key="sk-test")
        )
        with patch.dict(os.environ, _clean_env()):
            avail = orch.get_routing_matrix()["availableProviders"]
        self.assertTrue(avail["openai"])
        self.assertFalse(avail["openrouter"])
        self.assertFalse(avail["opencode"])


class _VerdictOrchestrator:
    def __init__(self, verdict):
        self.verdict = verdict

    def run_subtask(self, capability, text, local_fn, **kw):
        return {"ok": True, "provider": "openrouter", "result": {"text": self.verdict}}


class TestJudgeExecutionVerdict(unittest.TestCase):
    def _judge(self, verdict, dep_ok=True):
        coord = MultiAgentCoordinator(orchestrator=_VerdictOrchestrator(verdict))
        task = {
            "assignedAgent": "judge", "assignedModel": "openrouter",
            "objective": "fix bug and run tests", "input": {},
        }
        deps = {"t1": {"ok": dep_ok, "summary": "tests passed" if dep_ok else "tests failed"}}
        return coord._default_execute_node(task, deps, [0])

    def test_llm_fail_blocks_run_despite_ok_deps(self):
        res = self._judge("FAIL: unit tests were not actually run")
        self.assertFalse(res["ok"])
        self.assertEqual(res["judgeVerdict"], "FAIL")
        self.assertEqual(res["provider"], "openrouter")

    def test_llm_pass_with_ok_deps_passes(self):
        res = self._judge("PASS: evidence covers the objective")
        self.assertTrue(res["ok"])
        self.assertEqual(res["judgeVerdict"], "PASS")

    def test_llm_pass_never_overrides_failed_deps(self):
        res = self._judge("PASS: looks fine", dep_ok=False)
        self.assertFalse(res["ok"])
        self.assertEqual(res["failedDependencies"], ["t1"])


class TestProviderModelSyncAndCliFlags(unittest.TestCase):
    def test_settings_model_overrides_flow_to_judge_and_overview(self):
        orch = IntelligenceModelOrchestrator(
            settings_getter=lambda: _settings(
                openrouter_api_key="rk-123",
                openrouter_model="deepseek/deepseek-chat-v3-0324:free",
                judge_model="openrouter",
                opencode_cli_model="opencode/mimo-v2.6-flash-free",
                codex_cli_model="gpt-6.2-sol",
            )
        )
        coord = MultiAgentCoordinator(orchestrator=orch)
        import src.automation.agent_caller as _agent_caller
        with patch.dict(os.environ, _clean_env()):
            with patch.object(
                _agent_caller,
                "discover_pc_agents",
                return_value={
                    "hermesInstalled": False,
                    "allDetected": [
                        {"id": "opencode", "cliPath": "opencode.cmd"},
                        {"id": "codex", "cliPath": "codex.exe"},
                    ],
                },
            ):
                sel = coord.model_manager.select_model("judge", free_only=True)
                self.assertEqual(sel["key"], "openrouter")
                self.assertEqual(sel["modelId"], "deepseek/deepseek-chat-v3-0324:free")
                ov = coord.get_overview()
                self.assertEqual(ov["judgeModel"], "openrouter")
                self.assertEqual(ov["configuredModels"]["opencode_cli"], "opencode/mimo-v2.6-flash-free")
                self.assertEqual(ov["configuredModels"]["codex_cli"], "gpt-6.2-sol")

    def test_opencode_and_codex_receive_model_flag_and_devnull_stdin(self):
        import subprocess
        import src.automation.agent_caller as agent_caller

        calls = []

        def fake_run(cmd, **kw):
            calls.append((cmd, kw))
            out_flag = cmd.index("-o") + 1 if "-o" in cmd else -1
            if out_flag > 0:
                with open(cmd[out_flag], "w", encoding="utf-8") as f:
                    f.write("FINAL_CODEX_OK")
            return type("P", (), {"returncode": 0, "stdout": "OK", "stderr": ""})()

        with patch.object(
            agent_caller,
            "discover_pc_agents",
            return_value={
                "taskType": "coding",
                "hermesInstalled": False,
                "allDetected": [
                    {"id": "opencode", "cliPath": "opencode.cmd", "appName": None},
                    {"id": "codex", "cliPath": "codex.exe", "appName": None},
                ],
            },
        ), patch.object(subprocess, "run", side_effect=fake_run):
            oc_res = agent_caller.call_pc_agent(
                agent="opencode",
                task_type="coding",
                prompt="check bug",
                model="opencode/mimo-v2.6-flash-free",
            )
            self.assertTrue(oc_res["ok"])
            cx_res = agent_caller.call_pc_agent(
                agent="codex",
                task_type="coding",
                prompt="check bug",
                model="gpt-6.2-sol",
            )
            self.assertTrue(cx_res["ok"])
            self.assertEqual(cx_res["output"], "FINAL_CODEX_OK")

        self.assertIn("-m", calls[0][0])
        self.assertIn("opencode/mimo-v2.6-flash-free", calls[0][0])
        self.assertIs(calls[0][1]["stdin"], subprocess.DEVNULL)
        self.assertIn("-m", calls[1][0])
        self.assertIn("gpt-6.2-sol", calls[1][0])
        self.assertIs(calls[1][1]["stdin"], subprocess.DEVNULL)

    def test_per_role_provider_selectors_for_coding_research_review(self):
        orch = IntelligenceModelOrchestrator(
            settings_getter=lambda: _settings(
                openrouter_api_key="rk-123",
                openrouter_model="openai/gpt-5",
                coding_model="codex_cli",
                research_model="opencode_cli",
                review_model="openrouter",
                judge_model="codex_cli",
                codex_cli_model="gpt-6.2-sol",
                opencode_cli_model="opencode/mimo-v2.6-flash-free",
            )
        )
        coord = MultiAgentCoordinator(orchestrator=orch)
        import src.automation.agent_caller as _agent_caller
        with patch.dict(os.environ, _clean_env()):
            with patch.object(
                _agent_caller,
                "discover_pc_agents",
                return_value={
                    "hermesInstalled": False,
                    "allDetected": [
                        {"id": "opencode", "cliPath": "opencode.cmd"},
                        {"id": "codex", "cliPath": "codex.exe"},
                    ],
                },
            ):
                mm = coord.model_manager
                c_sel = mm.select_model("coding", free_only=True)
                r_sel = mm.select_model("research", free_only=True)
                v_sel = mm.select_model("review", free_only=True)
                j_sel = mm.select_model("judge", free_only=True)
                self.assertEqual(c_sel["key"], "codex_cli")
                self.assertEqual(c_sel["modelId"], "gpt-6.2-sol")
                self.assertEqual(r_sel["key"], "opencode_cli")
                self.assertEqual(r_sel["modelId"], "opencode/mimo-v2.6-flash-free")
                self.assertEqual(v_sel["key"], "openrouter")
                self.assertEqual(v_sel["modelId"], "openai/gpt-5")
                self.assertEqual(j_sel["key"], "codex_cli")
                ov = coord.get_overview()
                self.assertEqual(ov["roleProviders"]["coding"], "codex_cli")
                self.assertEqual(ov["roleProviders"]["research"], "opencode_cli")
                self.assertEqual(ov["roleProviders"]["review"], "openrouter")


if __name__ == "__main__":
    unittest.main()
