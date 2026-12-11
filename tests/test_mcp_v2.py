"""MCP v2: negotiation, stateless HTTP, resources/prompts, annotations,
lazy loading, reconnect, templates, 401 guidance."""
import json
import os
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("ROSE_DISABLE_CLICK_OVERLAY", "1")
os.environ.setdefault("ROSE_DISABLE_DESKTOP_HUD", "1")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.automation.mcp_client import MCP_TEMPLATES, McpClientManager

# Fake stdio server: rejects 2025-11-25 initialize, accepts 2025-06-18,
# serves annotated tools + resources + prompts, dies on first 'flaky' call
# is handled manager-side via reconnect test with a session stub instead.
_FAKE_STDIO = r"""
import json, sys
for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    msg = json.loads(line)
    rid, method = msg.get("id"), msg.get("method")
    params = msg.get("params") or {}
    def send(result):
        sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": rid, "result": result}) + "\n")
        sys.stdout.flush()
    def send_err(message):
        sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": rid,
            "error": {"code": -32602, "message": message}}) + "\n")
        sys.stdout.flush()
    if method == "initialize":
        if params.get("protocolVersion") == "2025-11-25":
            send_err("unsupported protocol version")
        else:
            send({"protocolVersion": params.get("protocolVersion"),
                  "serverInfo": {"name": "fake", "version": "1"},
                  "capabilities": {"tools": {}, "resources": {}, "prompts": {}}})
    elif method == "tools/list":
        send({"tools": [
            {"name": "read_thing", "description": "Read a thing safely",
             "inputSchema": {"type": "object", "properties": {}},
             "annotations": {"readOnlyHint": True}},
            {"name": "delete_thing", "description": "Delete a thing forever",
             "inputSchema": {"type": "object", "properties": {}},
             "annotations": {"destructiveHint": True}},
            {"name": "plain_thing", "description": "Do a plain thing",
             "inputSchema": {"type": "object", "properties": {}}},
        ]})
    elif method == "tools/call":
        send({"content": [{"type": "text", "text": "called " + params.get("name", "")}],
              "isError": False})
    elif method == "resources/list":
        send({"resources": [{"uri": "fake://doc/1", "name": "Doc One", "mimeType": "text/plain"}]})
    elif method == "resources/templates/list":
        send({"resourceTemplates": [{"uriTemplate": "fake://doc/{id}", "name": "Doc"}]})
    elif method == "resources/read":
        send({"contents": [{"uri": params.get("uri"), "text": "resource body"}]})
    elif method == "prompts/list":
        send({"prompts": [{"name": "greet", "description": "Greeting prompt"}]})
    elif method == "prompts/get":
        send({"description": "Greeting", "messages": [
            {"role": "user", "content": {"type": "text", "text": "hello"}}]})
"""


def _manager(tmp, **kw):
    return McpClientManager(config_path=os.path.join(tmp, "mcp.json"), **kw)


def _connect_fake(mgr):
    return mgr.upsert_server({
        "id": "fake", "name": "Fake", "transport": "stdio",
        "command": sys.executable, "args": ["-u", "-c", _FAKE_STDIO],
        "enabled": True, "auto_connect": True,
    }, connect=True)


class TestStdioV2(unittest.TestCase):
    def test_negotiation_resources_prompts_annotations(self):
        with tempfile.TemporaryDirectory() as tmp:
            mgr = _manager(tmp)
            try:
                res = _connect_fake(mgr)
                self.assertTrue(res["ok"], res)
                server = res["server"]
                self.assertEqual(server["protocolVersion"], "2025-06-18")
                self.assertEqual(server["mode"], "legacy")
                self.assertIn("resources", server["capabilities"])
                self.assertEqual(mgr.tool_policy("mcp__fake__read_thing")["readOnly"], True)
                self.assertEqual(mgr.tool_policy("mcp__fake__delete_thing")["destructive"], True)
                plain = mgr.tool_policy("mcp__fake__plain_thing")
                self.assertFalse(plain["readOnly"] or plain["destructive"] or plain["annotated"])
                resources = mgr.list_resources("fake")
                self.assertTrue(resources["ok"], resources)
                self.assertEqual(resources["resources"][0]["uri"], "fake://doc/1")
                self.assertEqual(resources["templates"][0]["uriTemplate"], "fake://doc/{id}")
                read = mgr.read_resource("fake", "fake://doc/1")
                self.assertIn("resource body", read["output"])
                prompts = mgr.list_prompts("fake")
                self.assertEqual(prompts["prompts"][0]["name"], "greet")
                got = mgr.get_prompt("fake", "greet")
                self.assertEqual(got["messages"][0]["content"]["text"], "hello")
            finally:
                mgr.close_all()

    def test_controller_annotation_approval(self):
        from src.automation.pc_controller import PcController

        with tempfile.TemporaryDirectory() as tmp:
            mgr = _manager(tmp)
            try:
                _connect_fake(mgr)
                ctrl = PcController(lambda: False, lambda _: None,
                                    mcp_manager=mgr, approval_level=lambda: "balanced")
                # readOnly: no approval dialog
                with patch.object(ctrl.approval, "ask", side_effect=AssertionError("must not ask")):
                    out = ctrl.execute("mcp__fake__read_thing", {})
                self.assertTrue(out["ok"], out)
                # destructive: approval asked, declined blocks
                with patch.object(ctrl.approval, "ask", return_value="declined") as ask:
                    out = ctrl.execute("mcp__fake__delete_thing", {})
                self.assertTrue(ask.called)
                self.assertFalse(out["ok"])
                self.assertTrue(out["doNotClaimDone"])
                # meta tools dispatch
                self.assertTrue(ctrl.execute("mcp_list_resources", {"server": "fake"})["ok"])
                self.assertTrue(ctrl.execute("mcp_search_tools", {"query": "delete thing"})["ok"])
            finally:
                mgr.close_all()


class _FakeHttpHandler(BaseHTTPRequestHandler):
    mode = "stateless"  # or "legacy" or "unauthorized"
    seen = []

    def log_message(self, *args):
        pass

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(length) or b"{}")
        type(self).seen.append((body.get("method"), dict(self.headers), body))
        method = body.get("method")
        if type(self).mode == "unauthorized":
            self.send_response(401)
            self.end_headers()
            self.wfile.write(b"unauthorized")
            return
        if type(self).mode == "legacy" and method == "server/discover":
            self._send({"jsonrpc": "2.0", "id": body.get("id"),
                        "error": {"code": -32601, "message": "method not found"}})
            return
        results = {
            "server/discover": {"protocolVersion": "2026-07-28",
                                "serverInfo": {"name": "fake-http", "version": "1"},
                                "capabilities": {"tools": {}}},
            "initialize": {"protocolVersion": (body.get("params") or {}).get("protocolVersion"),
                           "serverInfo": {"name": "fake-http", "version": "1"},
                           "capabilities": {"tools": {}}},
            "tools/list": {"tools": [{"name": "http_tool", "description": "HTTP tool",
                                      "inputSchema": {"type": "object", "properties": {}}}]},
            "tools/call": {"content": [{"type": "text", "text": "http ok"}], "isError": False},
        }
        self._send({"jsonrpc": "2.0", "id": body.get("id"),
                    "result": results.get(method, {})},
                   session=type(self).mode == "legacy")

    def _send(self, payload, session=False):
        data = json.dumps(payload).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        if session:
            self.send_header("Mcp-Session-Id", "sess-123")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


class TestHttpV2(unittest.TestCase):
    def _serve(self, mode):
        _FakeHttpHandler.mode = mode
        _FakeHttpHandler.seen = []
        server = ThreadingHTTPServer(("127.0.0.1", 0), _FakeHttpHandler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        return f"http://127.0.0.1:{server.server_address[1]}/mcp"

    def test_stateless_discover_and_headers(self):
        url = self._serve("stateless")
        with tempfile.TemporaryDirectory() as tmp:
            mgr = _manager(tmp)
            try:
                res = mgr.upsert_server({"id": "web", "transport": "http", "url": url}, connect=True)
                self.assertTrue(res["ok"], res)
                self.assertEqual(res["server"]["mode"], "stateless")
                self.assertEqual(res["server"]["protocolVersion"], "2026-07-28")
                out = mgr.call_tool("mcp__web__http_tool", {})
                self.assertTrue(out["ok"], out)
                call = [s for s in _FakeHttpHandler.seen if s[0] == "tools/call"][0]
                self.assertEqual(call[1].get("Mcp-Method"), "tools/call")
                self.assertEqual(call[1].get("Mcp-Name"), "http_tool")
                self.assertEqual(call[1].get("Mcp-Protocol-Version"), "2026-07-28")
                meta = call[2]["params"]["_meta"]
                self.assertEqual(meta["io.modelcontextprotocol/protocolVersion"], "2026-07-28")
            finally:
                mgr.close_all()

    def test_legacy_fallback(self):
        url = self._serve("legacy")
        with tempfile.TemporaryDirectory() as tmp:
            mgr = _manager(tmp)
            try:
                res = mgr.upsert_server({"id": "web", "transport": "http", "url": url}, connect=True)
                self.assertTrue(res["ok"], res)
                self.assertEqual(res["server"]["mode"], "legacy")
                self.assertTrue(mgr.call_tool("mcp__web__http_tool", {})["ok"])
            finally:
                mgr.close_all()

    def test_401_surfaces_authorization_guidance(self):
        url = self._serve("unauthorized")
        with tempfile.TemporaryDirectory() as tmp:
            mgr = _manager(tmp)
            try:
                res = mgr.upsert_server({"id": "web", "transport": "http", "url": url}, connect=True)
                self.assertFalse(res["ok"])
                self.assertIn("Authorization", res["error"])
            finally:
                mgr.close_all()


class TestLazyLoadingAndReconnect(unittest.TestCase):
    def test_lazy_declarations_and_search_activation(self):
        with tempfile.TemporaryDirectory() as tmp:
            mgr = _manager(tmp, declaration_limit=10)
            tools = [{"name": f"tool_{i}", "description": f"unique zebra tool {i}" if i == 42 else f"tool {i}",
                      "inputSchema": {"type": "object", "properties": {}}} for i in range(50)]
            mgr._servers["big"] = mgr._normalize_cfg({"id": "big", "transport": "stdio", "command": "x"})
            mgr._tools_by_server["big"] = tools
            mgr._rebuild_tool_lookup()
            decls = mgr.get_tool_declarations()
            self.assertLessEqual(len(decls), 10)
            self.assertNotIn("mcp__big__tool_42", [d["name"] for d in decls])
            hits = mgr.search_tools("zebra")
            self.assertEqual(hits["tools"][0]["name"], "mcp__big__tool_42")
            decls2 = [d["name"] for d in mgr.get_tool_declarations()]
            self.assertIn("mcp__big__tool_42", decls2)

    def test_reconnect_after_transport_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            mgr = _manager(tmp, reconnect_backoff=0)
            try:
                _connect_fake(mgr)
                # Kill the session process to simulate a dropped server.
                sess = mgr._sessions["fake"]
                sess.close()
                out = mgr.call_tool("mcp__fake__read_thing", {})
                self.assertTrue(out["ok"], out)
                self.assertIn("called read_thing", out["output"])
                server = mgr.list_servers()["servers"][0]
                self.assertGreaterEqual(server.get("reconnectAttempts", 0), 1)
            finally:
                mgr.close_all()


class TestTemplates(unittest.TestCase):
    def test_templates_refreshed(self):
        by_id = {t["id"]: t for t in MCP_TEMPLATES}
        self.assertNotIn(".", by_id["filesystem"]["args"])
        self.assertIn("${ROSE_MCP_FILESYSTEM_DIR}", by_id["filesystem"]["args"])
        self.assertEqual(by_id["github"]["transport"], "http")
        self.assertEqual(by_id["github"]["url"], "https://api.githubcopilot.com/mcp/")
        self.assertIn("Authorization", by_id["github"]["headers"])


if __name__ == "__main__":
    unittest.main()
