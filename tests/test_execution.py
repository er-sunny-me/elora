import asyncio
from contextlib import closing
from datetime import date, timedelta
import hashlib
import json
from pathlib import Path
import sqlite3
import tempfile
import threading
import time
import unittest
from http.server import ThreadingHTTPServer
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import httpx

from src.execution.engine import Engine
from src.execution.models import ExecutionError, Limits, Model, Models
from src.execution.planning import task
from src.execution.workspace import WorkspaceTools


def completion(text, tokens=8):
    return httpx.Response(200, json={"choices": [{"message": {"content": text}}], "usage": {"total_tokens": tokens}})


def model(key, **kwargs):
    return Model(key, key, key, f"https://{key}.example/v1/chat/completions", pricing="free",
                 free_until=str(date.today() + timedelta(days=1)), **kwargs)


class ExecutionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.calls = []
        self.inflight = self.peak = 0
        self.started = asyncio.Event()
        self.gate = asyncio.Event()
        self.gate.set()
        self.reply = lambda payload: completion("verified")

        async def respond(request):
            payload = json.loads(request.content)
            self.calls.append(payload)
            self.inflight += 1
            self.peak = max(self.peak, self.inflight)
            self.started.set()
            try:
                await self.gate.wait()
                await asyncio.sleep(0.06)
                return self.reply(payload)
            finally:
                self.inflight -= 1

        self.models = Models([model("first"), model("second")], True, Limits(),
                             transport=httpx.MockTransport(respond))
        self.tools = WorkspaceTools(self.root / "docs")
        self.engine = Engine(self.root / "db", self.models, self.tools)
        self.addAsyncCleanup(self.engine.close)

    def submit(self, **kw):
        return self.engine.submit("owner", {"objective": "write a summary", **kw})["request_id"]

    def record(self, rid):
        return next(r for r in self.engine.snapshot("owner")["runs"] if r["request_id"] == rid)

    async def done(self, rid):
        await asyncio.wait_for(asyncio.shield(self.engine.jobs[rid]), 8)
        return self.record(rid)

    async def until(self, rid, status):
        for _ in range(500):
            r = self.record(rid)
            if any(t["status"] == status for t in r["tasks"]):
                return r
            await asyncio.sleep(0.01)
        self.fail(f"Did not reach {status}: {self.record(rid)}")

    async def test_simple_single_agent_and_usage(self):
        r = await self.done(self.submit())
        self.assertEqual(r["decision"]["execution_mode"], "single")
        self.assertEqual(r["tasks"][0]["output"], "verified")
        self.assertEqual(r["resource_usage"]["calls"], 1)
        self.assertEqual(r["resource_usage"]["reported_tokens"], 8)

    async def test_parallel_and_dependency_order(self):
        async def measure(agents):
            self.peak = 0
            started = time.perf_counter()
            rid = self.submit(parallel_agents=agents, tasks=[task("a", "A"), task("b", "B"),
                                                             task("c", "Review", "review", ["a", "b"])])
            r = await self.done(rid)
            elapsed = time.perf_counter() - started
            a, b, c = r["tasks"]
            self.assertEqual(r["status"], "COMPLETED", r)
            self.assertGreaterEqual(c["started_at"], max(a["ended_at"], b["ended_at"]))
            return elapsed, self.peak, r["resource_usage"]
        serial, p1, _ = await measure(1)
        parallel, p2, usage = await measure(2)
        self.assertEqual((p1, p2), (1, 2))
        print(f"DAG benchmark serial={serial:.3f}s parallel={parallel:.3f}s peak={p2} calls={usage['calls']} reported_tokens={usage['reported_tokens']}")

    async def test_distinct_providers_overlap(self):
        r = await self.done(self.submit(mode="multi_model"))
        self.assertEqual(r["status"], "COMPLETED", r)
        self.assertEqual({t["used_model"] for t in r["tasks"][:2]}, {"first", "second"})
        self.assertEqual(self.peak, 2)

    async def test_complex_decision_and_invalid_output_fallback(self):
        def reply(p):
            if "JSON" in p["messages"][0]["content"]:
                return completion(json.dumps({"mode": "multi_agent", "reason": "Review depends on draft",
                    "tasks": [task("draft", "Draft"), task("review", "Review", "review", ["draft"])]}))
            return completion("draft")
        self.reply = reply
        r = await self.done(self.submit(objective="Draft a poem then review it"))
        self.assertEqual(r["decision"]["execution_mode"], "multi_agent")
        self.reply = lambda _: completion("bad plan")
        r = await self.done(self.submit(objective="Draft a poem then review it"))
        self.assertIn("invalid", r["decision"]["routing_reason"])
        self.assertEqual(r["status"], "COMPLETED")

    async def test_rate_limit_free_fallback_and_permanent_failure(self):
        self.reply = lambda p: httpx.Response(429) if p["model"] == "first" else completion("fallback")
        r = await self.done(self.submit())
        self.assertEqual(r["tasks"][0]["used_model"], "second")
        self.assertEqual(r["resource_usage"]["calls"], 2)
        self.reply = lambda _: httpx.Response(401)
        r = await self.done(self.submit())
        self.assertEqual(r["status"], "FAILED")
        self.assertEqual(r["resource_usage"]["calls"], 1)

    async def test_free_only_and_expiry_fail_closed(self):
        for i, pricing in enumerate(("paid", "unknown", "free")):
            m = list(self.models.registry.values())[i % 2]
            m.pricing = pricing
            m.free_until = "2000-01-01"
        r = await self.done(self.submit())
        self.assertIn("No eligible model", r["tasks"][0]["error"])
        self.assertFalse(self.calls)
        with self.assertRaises(ExecutionError):
            Model("a", "local", "b", "https://cloud.example/v1", pricing="local")

    async def test_cancel_inflight_and_block_dependents_only(self):
        self.gate.clear()
        rid = self.submit(tasks=[task("a", "a"), task("b", "b"), task("c", "c", deps=["a"])])
        await self.started.wait()
        await self.engine.control("owner", rid, "cancel", "a")
        self.gate.set()
        r = await self.done(rid)
        self.assertEqual([t["status"] for t in r["tasks"]], ["CANCELLED", "COMPLETED", "FAILED"])
        self.assertEqual(self.inflight, 0)

    async def test_pause_and_session_isolation(self):
        self.gate.clear()
        rid = self.submit(parallel_tasks=1, tasks=[task("a", "a"), task("b", "b")])
        await self.started.wait()
        await self.engine.control("owner", rid, "pause")
        self.gate.set()
        await self.until(rid, "COMPLETED")
        self.assertEqual(len(self.calls), 1)
        self.assertFalse(self.engine.snapshot("another")["runs"])
        with self.assertRaises(ExecutionError):
            await self.engine.control("another", rid, "cancel")
        await self.engine.control("owner", rid, "resume")
        self.assertEqual((await self.done(rid))["status"], "COMPLETED")

    async def test_dag_and_tool_validation(self):
        for items in ([task("x", "a", deps=["x"])], [task("a", "a", deps=["missing"])],
                      [task("a", "a", "tool", tool="run_powershell")],
                      [task("a", "a", "research", tool="write_document", input={"name": "a.md"})],
                      [task("a", "a", "tool", tool="read_document", input={"name": "../a.md"})]):
            with self.assertRaises(ExecutionError):
                self.submit(tasks=items)

    async def test_verification_correction_is_bounded(self):
        self.reply = lambda _: completion("ok" if len(self.calls) > 1 else "wrong")
        r = await self.done(self.submit(tasks=[task("a", "a", contains="ok")]))
        self.assertEqual(r["status"], "COMPLETED")
        self.assertIn("failed", self.calls[1]["messages"][1]["content"])
        self.reply = lambda _: completion("wrong")
        r = await self.done(self.submit(tasks=[task("b", "b", contains="ok")]))
        self.assertEqual(r["status"], "FAILED")
        self.assertEqual(r["resource_usage"]["calls"], 3)

    async def test_writes_conflict_and_recovery(self):
        def write(text):
            return self.submit(tasks=[task("save", "Save draft", "coding", tool="write_document",
                                           input={"name": "draft.md", "text": text})])
        ids = [write("first"), write("second")]
        for rid in ids:
            await self.until(rid, "WAITING_FOR_APPROVAL")
        self.assertFalse((self.tools.root / "draft.md").exists())
        jobs = [self.engine.jobs[rid] for rid in ids]
        for rid in ids:
            await self.engine.control("owner", rid, "approve", "save")
        await asyncio.gather(*jobs)
        runs = [self.record(rid) for rid in ids]
        self.assertEqual(sorted(r["status"] for r in runs), ["COMPLETED", "FAILED"])
        good = next(r for r in runs if r["status"] == "COMPLETED")
        path = self.tools.root / "draft.md"
        mtime = path.stat().st_mtime_ns
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        self.assertEqual(json.loads(good["tasks"][0]["output"])["sha256"], digest)
        # Crash window after the atomic write but before its completion checkpoint.
        good["status"] = good["tasks"][0]["status"] = "RUNNING"
        self.engine.save(good)
        self.engine.recover()
        replay = await self.done(good["request_id"])
        self.assertEqual(replay["status"], "COMPLETED")
        self.assertEqual(path.stat().st_mtime_ns, mtime)

    async def test_budget_survives_retry(self):
        self.models.limits.calls = 1
        r = await self.done(self.submit(tasks=[task("a", "a"), task("b", "b", deps=["a"])]))
        self.assertEqual(r["status"], "FAILED")
        key = r["request_id"]
        await self.engine.control("owner", key, "retry")
        self.assertEqual((await self.done(key))["resource_usage"]["calls"], 1)

    async def test_real_syntax_tool_and_dependency_inputs(self):
        r = await self.done(self.submit(tasks=[task("test", "Check code", "testing", tool="check_python",
                                                    input={"text": "x = 1"})]))
        self.assertEqual(json.loads(r["tasks"][0]["output"])["check"], "python_syntax")
        self.assertFalse(self.calls)
        with closing(sqlite3.connect(self.engine.db)) as conn:
            self.assertEqual(conn.execute("PRAGMA integrity_check").fetchone()[0], "ok")

    async def test_runtime_extension_and_scoped_temporary_agent(self):
        self.gate.clear()
        rid = self.submit(agents={"editor": {"role": "review", "instructions": "Use plain language", "model": "second"}},
                          tasks=[task("draft", "Draft")])
        await self.started.wait()
        self.engine.extend("owner", rid, [task("edit", "Edit", "editor", ["draft"])])
        self.gate.set()
        r = await self.done(rid)
        self.assertEqual(r["tasks"][1]["used_model"], "second")
        self.assertIn("Use plain language", self.calls[-1]["messages"][0]["content"])
        self.assertIn("verified", self.calls[-1]["messages"][1]["content"])

    async def test_syntax_failure_reassigns_only_producer(self):
        self.reply = lambda _: completion("bad(" if len(self.calls) == 1 else "a = 1")
        r = await self.done(self.submit(tasks=[task("code", "Write Python", "coding"),
            task("syntax", "Check", "testing", ["code"], tool="check_python", input={"from_task": "code"})]))
        self.assertEqual(r["status"], "COMPLETED", r)
        self.assertIn("syntax check failed", self.calls[-1]["messages"][1]["content"])
        self.assertEqual(r["resource_usage"]["tool_calls"], 2)

    async def test_no_credentials_in_checkpoint_or_response(self):
        self.models.secret = lambda name: "protected-value"
        with self.assertRaises(ExecutionError):
            self.submit(objective="Save protected-value")
        self.reply = lambda _: completion('{"password":"hidden", "result":"protected-value"}')
        r = await self.done(self.submit())
        self.assertEqual(json.loads(r["tasks"][0]["output"]), {"password": "[redacted]", "result": "[redacted]"})

    async def test_anthropic_response_and_usage(self):
        self.models.registry["first"].protocol = "anthropic"
        self.reply = lambda _: httpx.Response(200, json={"content": [{"type": "text", "text": "draft"}],
                   "stop_reason": "end_turn", "usage": {"input_tokens": 7, "output_tokens": 2}})
        r = await self.done(self.submit())
        self.assertEqual(r["resource_usage"]["reported_tokens"], 9)
        self.assertIn("system", self.calls[0])
        self.assertEqual(self.calls[0]["messages"][0]["role"], "user")

    async def test_decision_can_use_only_exact_user_grant(self):
        self.tools.root.mkdir()
        (self.tools.root / "note.md").write_text("source", encoding="utf-8")
        grant = {"role": "research", "tool": "read_document", "input": {"name": "note.md"}}
        def propose(name):
            return completion(json.dumps({"mode": "single", "reason": "Read the selected source",
                "tasks": [task("read", "Read", "research", tool="read_document", input={"name": name})]}))
        self.reply = lambda _: propose("note.md")
        r = await self.done(self.submit(authorized_tools=[grant]))
        self.assertEqual(json.loads(r["tasks"][0]["output"])["text"], "source")
        self.reply = lambda p: propose("private.md") if "JSON" in p["messages"][0]["content"] else completion("answer")
        r = await self.done(self.submit(authorized_tools=[grant]))
        self.assertEqual(r["resource_usage"]["tool_calls"], 0)
        self.assertIn("invalid", r["decision"]["routing_reason"])

    async def test_free_local_memory_retrieval_via_existing_controller(self):
        from src.automation.pc_controller import PcController
        from src.memory.memory_store import MemoryVectorStore
        store = MemoryVectorStore(str(self.root / "memory.db"), api_key_getter=lambda: "unused")
        store.save_memory("Favourite drink is tea", use_api_embedding=False)
        self.tools.controller = PcController(lambda: False, lambda _: None, memory_store=store)
        with patch("src.memory.memory_store.compute_gemini_embedding", side_effect=AssertionError("External embedding")):
            r = await self.done(self.submit(tasks=[task("recall", "Find preference", "research", tool="search_memory",
                                                        input={"query": "favourite drink"})]))
        self.assertEqual(r["status"], "COMPLETED", r)
        self.assertIn("tea", r["tasks"][0]["output"])
        self.assertFalse(self.calls)


class DashboardExecutionHttpTests(unittest.TestCase):
    def test_submit_approve_and_readback_over_real_dashboard_routes(self):
        from src.app import make_http_handler
        from src.execution.service import Service

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            backend = SimpleNamespace(workspace_info={"root": str(root)}, controller=None,
                                      settings=SimpleNamespace(api_key="", inception_api_key=""),
                                      memory_store=SimpleNamespace(db_path=str(root / "memory.db")),
                                      _broadcast=lambda e: None)
            with patch("src.voice.gemini_live.parse_env_file", return_value={}), patch.dict("os.environ", {}, clear=True):
                backend.execution = Service(backend)
            server = ThreadingHTTPServer(("127.0.0.1", 0), make_http_handler(backend))
            backend.http_port = server.server_port
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                url = f"http://127.0.0.1:{server.server_port}/api/execution"
                headers = {"X-Execution-Session": uuid4().hex}
                with httpx.Client(headers=headers, trust_env=False, timeout=5) as client:
                    self.assertEqual(client.get(url).json()["runs"], [])
                    res = client.post(url, json={"objective": "Save note", "tasks": [
                        task("save", "Save note", "tool", tool="write_document", input={"name": "note.md", "text": "hello"})]})
                    self.assertEqual(res.status_code, 202, res.text)
                    key = res.json()["request_id"]
                    def wait_for(state):
                        for _ in range(150):
                            record = client.get(url).json()["runs"][0]
                            if record["status"] == state:
                                return record
                            time.sleep(.025)
                        self.fail(f"Missing {state}: {record}")
                    wait_for("WAITING_FOR_APPROVAL")
                    command = {"request_id": key, "action": "approve", "task_id": "save"}
                    self.assertEqual(client.post(url + "/control", headers={"X-Execution-Session": uuid4().hex},
                                                 json=command).status_code, 400)
                    self.assertEqual(client.post(url + "/control", json=command).status_code, 200)
                    record = wait_for("COMPLETED")
                    self.assertEqual((root / "Execution Files" / "note.md").read_text(), "hello")
                    self.assertEqual(record["resource_usage"]["tool_calls"], 1)
                    self.assertEqual(client.get(url, headers={"Origin": "https://other.example"}).status_code, 403)
            finally:
                server.shutdown()
                thread.join()
                server.server_close()
                backend.execution.close()
