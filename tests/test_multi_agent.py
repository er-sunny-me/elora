import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from src.app import RosePcBackend

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.intelligence.multi_agent import (
    DecisionEngine,
    ModelManager,
    MultiAgentConfig,
    MultiAgentCoordinator,
    enhance_voice_prompt,
    validate_dag,
)
from src.intelligence.orchestrator import IntelligenceModelOrchestrator, ProviderCircuitBreaker, _ProviderFailure
from src.memory.memory_store import MemoryVectorStore
from src.automation.pc_controller import PcController


class TestMultiAgentEngine(unittest.TestCase):
    def test_simple_request_uses_single_agent(self):
        coord = MultiAgentCoordinator()
        res = coord.run("check system status")
        self.assertEqual(res["status"], "COMPLETED")
        self.assertEqual(res["mode"], "single")
        self.assertEqual(len(res["tasks"]), 1)

    def test_independent_tasks_run_genuinely_in_parallel_and_respect_dependencies(self):
        coord = MultiAgentCoordinator(config=MultiAgentConfig(max_concurrent_agents=3, max_concurrent_tasks=3))
        order = []
        active = [0]
        peak = [0]
        lock = threading.Lock()

        def exec_role(task, deps):
            with lock:
                active[0] += 1
                peak[0] = max(peak[0], active[0])
                order.append(("start", task["taskId"]))
            if task["taskId"] in ("a", "b"):
                time.sleep(0.12)
            with lock:
                order.append(("end", task["taskId"]))
                active[0] -= 1
            return {"ok": True, "val": task["taskId"], "deps": sorted(deps.keys())}

        for r in ("research", "coding", "judge"):
            coord.register_executor(r, exec_role)

        tasks = [
            coord._make_task("a", "run1", "Task A", "research", "local_heuristic", [], 1, 0),
            coord._make_task("b", "run1", "Task B", "coding", "local_heuristic", [], 1, 0),
            coord._make_task("c", "run1", "Task C", "judge", "local_heuristic", ["a", "b"], 2, 0),
        ]
        t0 = time.perf_counter()
        res = coord.run("Run A and B in parallel then C", custom_tasks=tasks)
        elapsed = time.perf_counter() - t0

        self.assertEqual(res["status"], "COMPLETED")
        self.assertGreaterEqual(peak[0], 2, "a and b must overlap concurrently")
        self.assertLess(elapsed, 0.22, f"Expected parallel run < 0.22s, got {elapsed:.3f}s")
        idx_end_a = order.index(("end", "a"))
        idx_end_b = order.index(("end", "b"))
        idx_start_c = order.index(("start", "c"))
        self.assertGreater(idx_start_c, max(idx_end_a, idx_end_b))

    def test_circular_dependency_rejected_before_execution(self):
        with self.assertRaises(ValueError):
            validate_dag([
                {"taskId": "a", "dependencies": ["b"]},
                {"taskId": "b", "dependencies": ["a"]},
            ])

    def test_multi_model_uses_distinct_models_and_free_only_blocks_paid(self):
        mm = ModelManager()
        mm.register_model("paid_gpt", {"modelId": "gpt-paid", "provider": "openai", "pricing": "paid", "roles": ["coding"]})
        mm.register_model("unknown_x", {"modelId": "x", "provider": "other", "pricing": "unknown", "roles": ["coding"]})

        with self.assertRaises(PermissionError):
            mm.select_model("coding", free_only=True, requested="paid_gpt")
        with self.assertRaises(PermissionError):
            mm.select_model("coding", free_only=True, requested="unknown_x")

        coord = MultiAgentCoordinator(config=MultiAgentConfig(execution_mode="multi_model", free_only=True))
        res = coord.run("Compare approaches for sorting", mode="multi_model")
        self.assertEqual(res["status"], "COMPLETED")
        models_used = {t["assignedModel"] for t in res["tasks"][:2]}
        self.assertGreaterEqual(len(models_used), 2)

    def test_decision_engine_invalid_llm_falls_back_deterministically(self):
        orch = IntelligenceModelOrchestrator()
        with patch.object(orch, "run_subtask", return_value={"ok": True, "result": {"text": "NOT VALID JSON"}}):
            dec = DecisionEngine(orch).decide(
                "Research Python asyncio, fix the bug, write tests and review everything",
                requested_mode="auto",
                use_llm_router=True,
            )
        self.assertEqual(dec["execution_mode"], "multi_agent")
        self.assertIn("research", dec["selected_agents"])
        self.assertIn("coding", dec["selected_agents"])
        self.assertIn("testing", dec["selected_agents"])

    def test_circuit_breaker_skips_failing_provider_until_cooldown(self):
        cb = ProviderCircuitBreaker(failure_threshold=2, cooldown_sec=30.0)
        self.assertTrue(cb.allow("mercury"))
        cb.record_failure("mercury")
        self.assertTrue(cb.allow("mercury"))
        cb.record_failure("mercury")
        self.assertFalse(cb.allow("mercury"))

        orch = IntelligenceModelOrchestrator()
        orch.sleep_fn = lambda _: None
        with (
            patch.object(orch, "_call_mercury", side_effect=_ProviderFailure("transient", "Mercury 503", 503)) as m_merc,
            patch.object(orch, "_call_gemini_text", return_value="gemini ok"),
        ):
            orch.run_subtask("nlu", "hi", lambda t: {"tag": "ok"}, use_llm=True, retries=2)
            # Threshold is 3 on default orchestrator -> tripped after 3 attempts; next call skips mercury
            m_merc.reset_mock()
            out2 = orch.run_subtask("nlu", "hi2", lambda t: {"tag": "ok"}, use_llm=True, retries=1)
            self.assertEqual(m_merc.call_count, 0)
            self.assertEqual(out2["provider"], "gemini")

    def test_failed_branch_isolates_unrelated_tasks_and_checkpoint_resumes(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            store = MemoryVectorStore(os.path.join(tmp, "mem.db"))
            coord = MultiAgentCoordinator(memory_store=store, config=MultiAgentConfig(max_retries_per_task=0))
            calls = []
            should_fail = [True]

            def research_fn(task, deps):
                calls.append("research")
                if should_fail[0]:
                    return {"ok": False, "error": "temporary fetch fail"}
                return {"ok": True, "data": "recovered"}

            def coding_fn(task, deps):
                calls.append("coding")
                return {"ok": True, "done": True}

            coord.register_executor("research", research_fn)
            coord.register_executor("coding", coding_fn)
            tasks = [
                coord._make_task("r1", "runx", "Research", "research", "local_heuristic", [], 1, 0),
                coord._make_task("c1", "runx", "Independent code", "coding", "local_heuristic", [], 1, 0),
                coord._make_task("c2", "runx", "Depends on r1", "coding", "local_heuristic", ["r1"], 2, 0),
            ]
            res1 = coord.run("Test failure isolation", custom_tasks=tasks)
            self.assertEqual(res1["status"], "PARTIAL")
            by_id = {t["taskId"]: t for t in res1["tasks"]}
            self.assertEqual(by_id["c1"]["status"], "COMPLETED")
            self.assertEqual(by_id["r1"]["status"], "FAILED")
            self.assertEqual(by_id["c2"]["status"], "FAILED")

            # Resume from checkpoint: c1 must NOT re-execute!
            should_fail[0] = False
            calls.clear()
            res2 = coord.resume_run(res1["runId"])
            self.assertEqual(res2["status"], "COMPLETED")
            self.assertNotIn("c1", calls)
            self.assertIn("research", calls)

    def test_unauthorized_tool_blocked_and_bounded_verification_retry(self):
        coord = MultiAgentCoordinator(config=MultiAgentConfig(max_retries_per_task=1, task_verification=True))
        blocked = coord.execute_tool_guarded("research", "write_file", {"path": "x.txt", "content": "hi"})
        self.assertFalse(blocked["ok"])
        self.assertTrue(blocked["blocked"])

        attempts = [0]

        def flaky_verify(task, deps):
            attempts[0] += 1
            return {"ok": True, "verified": False, "verificationNote": "still missing output"}

        coord.register_executor("general", flaky_verify)
        res = coord.run("simple check", mode="single")
        self.assertEqual(res["status"], "FAILED")
        self.assertEqual(attempts[0], 2)  # initial + 1 retry (bounded)

    def test_cancellation_and_concurrent_file_write_safety(self):
        coord = MultiAgentCoordinator()
        started = threading.Event()
        release = threading.Event()

        def slow_task(task, deps):
            started.set()
            release.wait(1.0)
            return {"ok": True}

        coord.register_executor("general", slow_task)
        rec = coord.run("slow", mode="single", background=True)
        self.assertTrue(started.wait(1.0))
        self.assertTrue(coord.cancel_run(rec["runId"]))
        release.set()
        time.sleep(0.08)
        self.assertEqual(coord.get_run(rec["runId"])["status"], "CANCELLED")

        # Concurrent write_file calls to the same path must never interleave/corrupt
        with tempfile.TemporaryDirectory() as tmp:
            p = os.path.join(tmp, "shared.txt")
            ctrl = PcController(lambda: False, lambda _: None)

            def writer(ch):
                return ctrl.execute("write_file", {"path": p, "content": ch * 5000})

            from concurrent.futures import ThreadPoolExecutor
            with ThreadPoolExecutor(max_workers=4) as ex:
                outs = list(ex.map(writer, ["A", "B", "C", "D"]))
            self.assertTrue(all(o["ok"] and o["verified"] for o in outs))
            data = Path(p).read_text(encoding="utf-8")
            self.assertEqual(len(set(data)), 1)
            self.assertEqual(len(data), 5000)

    def test_voice_supervisor_prompt_enhancer_and_run_multi_agent_tool(self):
        pkg = enhance_voice_prompt("mera repo bug fix karke tests chalao", working_dir="C:/proj")
        self.assertIn("Objective:", pkg["enhancedPrompt"])
        self.assertIn("Acceptance Criteria:", pkg["enhancedPrompt"])

        coord = MultiAgentCoordinator()
        ctrl = PcController(lambda: False, lambda _: None, multi_agent_coordinator=coord)
        res = ctrl.execute(
            "run_multi_agent",
            {
                "rawRequest": "bug fix aur test karo",
                "enhancedPrompt": "Inspect repo, fix bug, and verify tests pass",
                "executionMode": "multi_agent",
                "acceptanceCriteria": ["All unit tests pass"],
            },
        )
        self.assertTrue(res["ok"], res)
        self.assertTrue(res["verified"])
        self.assertEqual(res["executionMode"], "multi_agent")
        status_res = ctrl.execute("get_multi_agent_status", {"runId": res["runId"]})
        self.assertTrue(status_res["ok"])
        self.assertEqual(status_res["status"], "COMPLETED")

    def test_self_repair_loop_and_live_supervisor_notification(self):
        coord = MultiAgentCoordinator(config=MultiAgentConfig(max_retries_per_task=1, task_verification=True))
        coding_runs = []
        test_runs = []

        def coding_fn(task, deps):
            coding_runs.append(task.get("feedback", ""))
            return {"ok": True, "summary": f"patched ({len(coding_runs)})"}

        def testing_fn(task, deps):
            test_runs.append(len(coding_runs))
            if len(coding_runs) < 2:
                return {"ok": False, "error": "AssertionError in test_x"}
            return {"ok": True, "verified": True, "summary": "All tests pass"}

        coord.register_executor("coding", coding_fn)
        coord.register_executor("testing", testing_fn)

        tasks = [
            coord._make_task("c1", "rep", "Code fix", "coding", "local_heuristic", [], 1, 0),
            coord._make_task("t1", "rep", "Run tests", "testing", "local_heuristic", ["c1"], 2, 0),
        ]
        res = coord.run("Fix and test", custom_tasks=tasks)
        self.assertEqual(res["status"], "COMPLETED")
        self.assertEqual(len(coding_runs), 2)
        self.assertIn("AssertionError", coding_runs[1])
        self.assertGreaterEqual(len(test_runs), 2)
        self.assertIn("voiceSummary", res["result"])

        # Background terminal notification feeds connected Gemini Live once
        backend = RosePcBackend.__new__(RosePcBackend)
        backend._lock = threading.RLock()
        backend._notified_ma_runs = set()
        backend._ws_loop = None
        backend._ws_clients = set()
        backend._append_log = Mock()
        backend.live_client = Mock(is_connected=True)
        backend._on_multi_agent_update(res)
        backend._on_multi_agent_update(res)  # duplicate terminal update must not notify twice
        backend.live_client.send_text_prompt_threadsafe.assert_called_once()
        backend._append_log.assert_called_once()


if __name__ == "__main__":
    unittest.main()
