import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.core.approval import needs_approval
from src.automation.mcp_client import McpClientManager
from src.automation.pc_controller import PC_TOOL_DECLARATIONS, PcController


_MOCK_STDIO_MCP_SCRIPT = r"""
import json, sys

for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    msg = json.loads(line)
    req_id = msg.get("id")
    method = msg.get("method")
    if method == "initialize":
        resp = {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": "2024-11-05",
                "serverInfo": {"name": "mock-mcp", "version": "1.0.0"},
                "capabilities": {"tools": {}},
            },
        }
        sys.stdout.write(json.dumps(resp) + "\n")
        sys.stdout.flush()
    elif method == "tools/list":
        resp = {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "tools": [
                    {
                        "name": "echo_tool",
                        "description": "Echoes input text back to caller",
                        "inputSchema": {
                            "type": "object",
                            "properties": {
                                "text": {"type": "string", "description": "Text to echo"}
                            },
                            "required": ["text"],
                        },
                    }
                ]
            },
        }
        sys.stdout.write(json.dumps(resp) + "\n")
        sys.stdout.flush()
    elif method == "tools/call":
        params = msg.get("params") or {}
        args = params.get("arguments") or {}
        resp = {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "content": [{"type": "text", "text": f"ECHO:{args.get('text', '')}"}],
                "isError": False,
            },
        }
        sys.stdout.write(json.dumps(resp) + "\n")
        sys.stdout.flush()
"""


class TestMcpClient(unittest.TestCase):
    def test_stdio_mcp_lifecycle_persistence_and_controller_bridge(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = os.path.join(tmp, "mcp_servers.json")
            events = []
            mgr = McpClientManager(config_path=cfg_path, on_change=lambda: events.append(True))
            try:
                res = mgr.upsert_server(
                    {
                        "id": "demo_srv",
                        "name": "Demo Server",
                        "transport": "stdio",
                        "command": sys.executable,
                        "args": ["-u", "-c", _MOCK_STDIO_MCP_SCRIPT],
                        "enabled": True,
                        "auto_connect": True,
                    },
                    connect=True,
                )
                self.assertEqual(res["server"]["status"], "connected")
                self.assertEqual(res["server"]["toolCount"], 1)
                self.assertTrue(len(events) >= 1)

                decls = mgr.get_tool_declarations()
                self.assertEqual(len(decls), 1)
                self.assertEqual(decls[0]["name"], "mcp__demo_srv__echo_tool")

                ctrl = PcController(
                    should_send_screenshots=lambda: False,
                    send_video_frame=lambda _b: None,
                    mcp_manager=mgr,
                    approval_level=lambda: "full_access",
                )
                merged = ctrl.get_tool_declarations()
                self.assertEqual(len(merged), len(PC_TOOL_DECLARATIONS) + 1)

                out = ctrl.execute("mcp__demo_srv__echo_tool", {"text": "hello rose"})
                self.assertTrue(out.get("ok"), out)
                self.assertIn("ECHO:hello rose", str(out))

                # Approval gate blocks unconfirmed MCP tool under balanced/ask
                self.assertTrue(needs_approval("balanced", "mcp__demo_srv__echo_tool", {}))
                self.assertFalse(needs_approval("full_access", "mcp__demo_srv__echo_tool", {}))

                # Reloading config from disk preserves definition
                with open(cfg_path, "r", encoding="utf-8") as f:
                    saved = json.load(f)
                self.assertEqual(saved["servers"][0]["id"], "demo_srv")

                mgr2 = McpClientManager(config_path=cfg_path)
                listed = mgr2.list_servers()
                self.assertEqual(len(listed["servers"]), 1)
                self.assertEqual(listed["servers"][0]["id"], "demo_srv")

                disc = mgr.disconnect_server("demo_srv")
                self.assertTrue(disc["ok"])
                self.assertEqual(len(mgr.get_tool_declarations()), 0)

                deleted = mgr.delete_server("demo_srv")
                self.assertTrue(deleted["ok"])
                self.assertEqual(len(mgr.list_servers()["servers"]), 0)
            finally:
                mgr.close_all()


if __name__ == "__main__":
    unittest.main()
