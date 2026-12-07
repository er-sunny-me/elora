"""Tests for SOUL.md / IDENTITY.md / MEMORY.md and MemoryConsolidatorAgent."""
import json
import os
import tempfile
import threading
import unittest
import urllib.request
from http.server import HTTPServer

os.environ.setdefault("ROSE_DISABLE_CLICK_OVERLAY", "1")
os.environ.setdefault("ROSE_DISABLE_DESKTOP_HUD", "1")

from src.app import make_http_handler
from src.memory.memory_consolidator import (
    IDENTITY_MAX_CHARS,
    MAX_DIGESTS,
    MEMORY_MAX_CHARS,
    MemoryConsolidatorAgent,
    extract_preferences_and_reasons,
)
from src.memory.memory_store import MemoryVectorStore


class _FakeOrchestrator:
    def __init__(self, payload: dict | None = None):
        self.calls = 0
        self.payload = payload or {}

    def run_subtask(self, role: str, prompt: str, fallback_fn, use_llm: bool = True, retries: int = 1, **kwargs):
        self.calls += 1
        return {"ok": True, "result": {"text": json.dumps(self.payload)}}


class TestMemoryConsolidator(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.ws_root = os.path.join(self.tmp.name, "Rose_AI_Workspace")
        self.db_path = os.path.join(self.tmp.name, "test_mem.db")
        self.store = MemoryVectorStore(db_path=self.db_path)

    def tearDown(self):
        self.tmp.cleanup()

    def test_files_seeded_and_not_overwritten(self):
        agent = MemoryConsolidatorAgent(self.store, workspace_root=self.ws_root)
        res = agent.read_files()
        self.assertTrue(res["ok"])
        self.assertTrue(os.path.isfile(res["paths"]["soul"]))
        self.assertTrue(os.path.isfile(res["paths"]["identity"]))
        self.assertTrue(os.path.isfile(res["paths"]["memory"]))
        self.assertIn("IDENTITY.md", res["identity"])

        # Custom edit must not be overwritten by ensure_files()
        custom_soul = "# SOUL.md — Custom\n- Custom rule preserved.\n"
        agent.write_files(soul=custom_soul)
        agent.ensure_files()
        res2 = agent.read_files()
        self.assertIn("Custom rule preserved", res2["soul"])

    def test_deterministic_hinglish_preferences_reasons_and_grammar(self):
        sample = (
            "Main ek tech YouTuber aur developer hoon. "
            "Main ASUS laptop par local AI models ka video bana raha hoon, bol chuka hu pehle bhi. "
            "Mujhe Python pasand hai kyunki prototyping tez hoti hai. "
            "Mujhe slow cloud APIs nahi pasand kyunki latency zyada hoti hai."
        )
        ext = extract_preferences_and_reasons(sample)
        self.assertIn("Masculine", ext["grammar"])
        self.assertTrue(any("tech YouTuber" in w for w in ext["work"]))
        self.assertTrue(any("Python" in x["what"] and "prototyping" in x["why"] for x in ext["likes"]))
        self.assertTrue(any("slow cloud APIs" in x["what"] and "latency" in x["why"] for x in ext["dislikes"]))
        self.assertTrue(any("ASUS laptop" in f for f in ext["active_focus"]))

        agent = MemoryConsolidatorAgent(self.store, workspace_root=self.ws_root)
        agent.record_turn("User", sample, source="voice")
        files = agent.read_files()
        self.assertIn("Masculine Hindi/Hinglish", files["identity"])
        self.assertIn("Python", files["identity"])
        self.assertIn("prototyping", files["identity"])
        self.assertIn("slow cloud APIs", files["identity"])

    def test_trivial_session_skipped_with_zero_llm_calls(self):
        orch = _FakeOrchestrator({"session_digest": "should not run"})
        agent = MemoryConsolidatorAgent(self.store, workspace_root=self.ws_root, orchestrator=orch)
        agent.record_turn("User", "hello", source="voice")
        agent.record_turn("User", "ok", source="voice")
        agent.record_turn("User", "volume up", source="voice")

        res = agent.consolidate(reason="voice_session_end")
        self.assertTrue(res["ok"])
        self.assertTrue(res["skipped"])
        self.assertEqual(orch.calls, 0)

    def test_llm_consolidation_and_rolling_compression_caps(self):
        orch = _FakeOrchestrator(
            {
                "name": "Aryan",
                "grammar": "Masculine Hindi/Hinglish (kar rahe hain)",
                "work": ["Creator making AI & PC hardware YouTube videos"],
                "likes": [{"what": "Local LLMs", "why": "runs offline with full privacy"}],
                "dislikes": [{"what": "Bloated prompts", "why": "wastes context tokens"}],
                "active_focus": ["Fixing Rose memory and floating 2D HUD"],
                "durable_facts": ["Primary dev machine runs Windows with Python 3.12 and Vite frontend"],
                "session_digest": "Configured Rose memory consolidator with SOUL/IDENTITY/MEMORY",
            }
        )
        agent = MemoryConsolidatorAgent(self.store, workspace_root=self.ws_root, orchestrator=orch)

        # Simulate > MAX_DIGESTS historical digests to verify rolling compression cap
        old_digests = "\n".join(f"- [01-0{i} 10:00] Old digest item {i}" for i in range(1, 12))
        agent.write_files(
            memory=f"# MEMORY.md — Compressed Long-Term Memory\n## Durable Facts\n- Fact A\n## Recent Session Digests\n{old_digests}\n"
        )

        agent.record_turn(
            "User",
            "Mera naam Aryan hai, mujhe Local LLMs pasand hai kyunki offline privacy milti hai.",
            source="voice",
        )
        agent.record_turn("Rose", "Samajh gayi Aryan, maine note kar liya!", source="voice")

        res = agent.consolidate(reason="voice_session_end")
        self.assertTrue(res["ok"])
        self.assertFalse(res["skipped"])
        self.assertEqual(orch.calls, 1)

        files = res["files"]
        self.assertLessEqual(len(files["identity"]), IDENTITY_MAX_CHARS)
        self.assertLessEqual(len(files["memory"]), MEMORY_MAX_CHARS)
        self.assertIn("Aryan", files["identity"])
        self.assertIn("Local LLMs — Why: runs offline with full privacy", files["identity"])
        self.assertIn("Configured Rose memory consolidator", files["memory"])

        digest_section = files["memory"].split("## Recent Session Digests")[1]
        digest_lines = [ln for ln in digest_section.splitlines() if ln.strip().startswith("- ")]
        self.assertLessEqual(len(digest_lines), MAX_DIGESTS)

        compact = agent.build_compact_prompt_context(query="offline privacy LLM", max_chars=2600)
        self.assertLessEqual(len(compact), 2600)
        self.assertIn("IDENTITY.md", compact)
        self.assertIn("MEMORY.md", compact)
        self.assertIn("SOUL.md", compact)
        self.assertIn("Relevant Recall:", compact)

    def test_http_memory_files_endpoints(self):
        agent = MemoryConsolidatorAgent(self.store, workspace_root=self.ws_root)
        broadcasts = []

        class _StubBackend:
            consolidator = agent
            workspace_info = {"root": self.ws_root, "paths": {}}
            http_port = 0

            def _broadcast(self, payload):
                broadcasts.append(payload)

        stub = _StubBackend()
        handler_cls = make_http_handler(stub)
        server = HTTPServer(("127.0.0.1", 0), handler_cls)
        port = server.server_address[1]
        stub.http_port = port
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/memory-files") as resp:
                data = json.loads(resp.read().decode("utf-8"))
            self.assertTrue(data["ok"])
            self.assertIn("IDENTITY.md", data["identity"])

            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/memory-files",
                data=json.dumps({"identity": "# IDENTITY.md\n## Basic Info\n- Name: Tester\n"}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req) as resp:
                saved = json.loads(resp.read().decode("utf-8"))
            self.assertTrue(saved["ok"])
            self.assertIn("Name: Tester", saved["identity"])

            agent.record_turn(
                "User",
                "Mujhe FastAPI pasand hai kyunki async aur clean hai, main backend engineer hoon.",
                source="chat",
            )
            req2 = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/memory-files/consolidate",
                data=json.dumps({"reason": "manual_compress", "force": True}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req2) as resp:
                comp = json.loads(resp.read().decode("utf-8"))
            self.assertTrue(comp["ok"])
            self.assertFalse(comp["skipped"])
            self.assertIn("FastAPI", comp["memoryFiles"]["identity"])
            self.assertGreaterEqual(len(broadcasts), 2)
        finally:
            server.shutdown()
            server.server_close()

    def test_workflow_memory_extraction_and_empty_query_voice_recall(self):
        agent = MemoryConsolidatorAgent(self.store, workspace_root=self.ws_root)
        agent.record_turn(
            "User",
            "Maine Google Keep note mein n8n video ka title aur description rakha hai, YouTube Studio mein draft kar do taaki main check karke post karun.",
            source="voice",
        )
        self.store.set_profile("name", "Alone")
        ctx = agent.build_compact_prompt_context(query="")
        self.assertIn("Alone", ctx)
        self.assertIn("Google Keep", ctx)
        self.assertIn("YouTube Studio", ctx)
        self.assertIn("n8n", ctx)


if __name__ == "__main__":
    unittest.main()
