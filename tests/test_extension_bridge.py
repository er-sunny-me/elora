"""Tests for Chrome Extension MV3 files, ChromeExtensionBridge WebSocket RPC, and PcController routing."""
import asyncio
import json
import os
from pathlib import Path
import re
import threading
import time
import unittest
from unittest.mock import patch

import websockets

os.environ.setdefault("ROSE_DISABLE_CLICK_OVERLAY", "1")
os.environ.setdefault("ROSE_DISABLE_DESKTOP_HUD", "1")

from src.automation.extension_bridge import ChromeExtensionBridge
from src.automation.pc_controller import PcController
from src.core.paths import CHROME_EXTENSION_DIR


class TestChromeExtensionFiles(unittest.TestCase):
    def test_manifest_and_extension_bundle_valid(self):
        self.assertTrue(CHROME_EXTENSION_DIR.is_dir())
        for rel in (
            "manifest.json",
            "background.js",
            "content_overlay.js",
            "popup.html",
            "popup.js",
            "icons/icon16.png",
            "icons/icon48.png",
            "icons/icon128.png",
        ):
            self.assertTrue((CHROME_EXTENSION_DIR / rel).is_file(), f"Missing {rel}")

        manifest = json.loads((CHROME_EXTENSION_DIR / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["manifest_version"], 3)
        for perm in ("tabs", "tabGroups", "scripting", "alarms"):
            self.assertIn(perm, manifest["permissions"])

        bg = (CHROME_EXTENSION_DIR / "background.js").read_text(encoding="utf-8")
        self.assertIn("Rose Agent", bg)
        self.assertIn("chrome.tabGroups.update", bg)
        self.assertIn("chrome.tabs.onActivated.addListener", bg)
        ov = (CHROME_EXTENSION_DIR / "content_overlay.js").read_text(encoding="utf-8")
        self.assertIn("Controlled by Rose Agent", ov)


class TestChromeExtensionBridgeRpc(unittest.TestCase):
    def test_live_websocket_rpc_and_controller_routing(self):
        bridge = ChromeExtensionBridge()
        seen_commands = []
        ready = threading.Event()
        port_box = {}
        stop_flag = {}

        async def run_server():
            async def handler(ws):
                async for raw in ws:
                    msg = json.loads(raw)
                    if msg.get("type") == "extension_hello":
                        bridge.attach(ws, asyncio.get_running_loop(), msg)
                        await ws.send(json.dumps({"type": "extension_ack", "ok": True}))
                    else:
                        bridge.handle_message(msg)
                bridge.detach(ws)

            async with websockets.serve(
                handler,
                "127.0.0.1",
                0,
                origins=[re.compile(r"^chrome-extension://[a-p]{32}$")],
            ) as srv:
                port_box["port"] = srv.sockets[0].getsockname()[1]
                stop_flag["ev"] = asyncio.Event()
                stop_flag["loop"] = asyncio.get_running_loop()
                ready.set()
                await stop_flag["ev"].wait()

        t = threading.Thread(target=lambda: asyncio.run(run_server()), daemon=True)
        t.start()
        self.assertTrue(ready.wait(3))
        port = port_box["port"]

        client_ready = threading.Event()

        async def run_ext_client():
            async with websockets.connect(
                f"ws://127.0.0.1:{port}",
                origin="chrome-extension://abcdefghijklmnopabcdefghijklmnop",
            ) as ws:
                await ws.send(json.dumps({"type": "extension_hello", "version": "1.0.0"}))
                ack = json.loads(await ws.recv())
                self.assertTrue(ack["ok"])
                client_ready.set()
                async for raw in ws:
                    req = json.loads(raw)
                    if req.get("type") == "extension_command":
                        seen_commands.append((req["command"], req["args"]))
                        cmd = req["command"]
                        args = req["args"]
                        if cmd == "open_url":
                            res = {
                                "ok": True,
                                "provider": "chrome-extension",
                                "tabId": 77,
                                "grouped": "Rose Agent",
                                "background": args.get("background", False),
                                "url": args.get("url"),
                            }
                        elif cmd == "fill":
                            res = {
                                "ok": True,
                                "verified": True,
                                "provider": "chrome-extension",
                                "tabId": args.get("tabId", 77),
                                "readBack": args.get("text"),
                            }
                        elif cmd == "scroll":
                            res = {"ok": True, "verified": True, "provider": "chrome-extension", "scrollY": 700}
                        elif cmd == "tabs":
                            res = {"ok": True, "provider": "chrome-extension", "released": 1}
                        else:
                            res = {"ok": True, "provider": "chrome-extension"}
                        await ws.send(json.dumps({"type": "extension_result", "requestId": req["requestId"], "result": res}))

        ct = threading.Thread(target=lambda: asyncio.run(run_ext_client()), daemon=True)
        ct.start()
        try:
            self.assertTrue(client_ready.wait(3))
            deadline = time.monotonic() + 2.0
            while not bridge.is_connected() and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertTrue(bridge.is_connected())

            ctrl = PcController(lambda: False, lambda _: None, extension_bridge=bridge)
            with patch.object(ctrl, "_push_screen_frame") as mock_push:
                r1 = ctrl.execute("browser_open", {"url": "https://studio.youtube.com", "background": True})
                self.assertTrue(r1["ok"], r1)
                self.assertEqual(r1["provider"], "chrome-extension")
                self.assertEqual(r1["grouped"], "Rose Agent")
                self.assertTrue(r1["background"])
                mock_push.assert_not_called()  # background mode does not disturb screen

                r2 = ctrl.execute("browser_fill", {"target": "Description", "text": "Hello n8n", "tabId": 77})
                self.assertTrue(r2["ok"])
                self.assertTrue(r2["verified"])
                self.assertEqual(r2["readBack"], "Hello n8n")

                r3 = ctrl.execute("browser_scroll", {"direction": "down", "pixels": 700, "tabId": 77})
                self.assertTrue(r3["ok"])
                self.assertEqual(r3["scrollY"], 700)

                r4 = ctrl.execute("browser_close", {})
                self.assertTrue(r4["ok"])
                self.assertEqual(r4["released"], 1)

            self.assertEqual(
                [c[0] for c in seen_commands],
                ["open_url", "fill", "scroll", "tabs"],
            )
            self.assertEqual(seen_commands[3][1]["action"], "release")

            # Verify disallowed external web origin is rejected
            async def try_bad_origin():
                with self.assertRaises(Exception):
                    async with websockets.connect(f"ws://127.0.0.1:{port}", origin="https://evil.example"):
                        pass

            asyncio.run(try_bad_origin())
        finally:
            if "loop" in stop_flag and "ev" in stop_flag:
                stop_flag["loop"].call_soon_threadsafe(stop_flag["ev"].set)


class DragRoutingTests(unittest.TestCase):
    def test_drag_routes_through_call_with_value(self):
        # Regression: drag() once called a non-existent self._command and
        # crashed live with AttributeError before reaching the extension.
        bridge = ChromeExtensionBridge()
        seen = {}

        def fake_call(command, args=None, timeout=16.0):
            seen["command"] = command
            seen["args"] = args
            return {"ok": True}

        bridge.call = fake_call
        res = bridge.drag("@e3", value=3.5)
        self.assertTrue(res["ok"])
        self.assertEqual(seen["command"], "drag")
        self.assertEqual(seen["args"]["target"], "@e3")
        self.assertEqual(seen["args"]["value"], 3.5)


if __name__ == "__main__":
    unittest.main()
