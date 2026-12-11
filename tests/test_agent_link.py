"""Agent Link Phase 1: tailnet agent-to-agent API.

Security assertions throughout: no token / wrong token -> 401, the
token never appears in any response or event, no Tailscale IP -> no
bind, regeneration kills the old token, rate limits hold.
"""
import json
import sys
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.core.agent_link import (
    AgentLinkService,
    detect_tailscale,
    generate_pairing_token,
    is_tailscale_ip,
    parse_tailscale_status,
)

TOKEN = "rose-link-test-token-0123456789"


class FakeClock:
    def __init__(self):
        self.now = 1_000_000.0

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


def make_service(**overrides):
    state = {"enabled": True, "token": TOKEN}
    events = []
    calls = []

    def handler(peer, text, kind):
        calls.append((peer, text, kind))
        return f"reply to {peer}: {text}"

    kwargs = dict(
        enabled_getter=lambda: state["enabled"],
        token_getter=lambda: state["token"],
        hello_provider=lambda: {
            "name": "Rose",
            "device": "xyz",
            "version": "abc1234",
            "capabilities": ["hello", "status", "message", "task"],
        },
        status_provider=lambda: {"state": "idle", "voiceOn": False, "busy": False},
        message_handler=handler,
        on_event=events.append,
        detector=lambda: {"available": False, "ip": "", "name": "", "dnsName": "",
                          "error": "Tailscale not detected"},
    )
    kwargs.update(overrides)
    return AgentLinkService(**kwargs), state, events, calls


class HttpFixture(unittest.TestCase):
    """Real HTTP against the Agent Link handler on loopback.

    sync() itself only ever binds a tailnet IP (tested separately);
    here the handler is mounted directly so the protocol + auth can
    be exercised end to end on this VM.
    """

    def setUp(self):
        self.service, self.state, self.events, self.calls = make_service()
        self.server = ThreadingHTTPServer(
            ("127.0.0.1", 0), self.service._make_handler()
        )
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()

    def request(self, method, path, body=None, token=TOKEN):
        url = f"http://127.0.0.1:{self.port}{path}"
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(url, data=data, method=method)
        if token is not None:
            req.add_header("Authorization", f"Bearer {token}")
        if data:
            req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read().decode())
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode())

    def assert_no_token(self, payload):
        self.assertNotIn(TOKEN, json.dumps(payload))
        self.assertNotIn(TOKEN, json.dumps(self.events))


class TestAuth(HttpFixture):
    def test_missing_token_401(self):
        code, body = self.request("GET", "/agent/hello", token=None)
        self.assertEqual(code, 401)
        self.assert_no_token(body)

    def test_wrong_token_401_and_event_without_token(self):
        code, body = self.request("GET", "/agent/hello", token="wrong-token-value")
        self.assertEqual(code, 401)
        self.assertNotIn("wrong-token-value", json.dumps(self.events))
        self.assertTrue(any(e["kind"] == "auth_failed" for e in self.events))

    def test_regenerated_token_invalidates_old(self):
        code, _ = self.request("GET", "/agent/hello?from=rose-vps")
        self.assertEqual(code, 200)
        self.state["token"] = generate_pairing_token()
        code, _ = self.request("GET", "/agent/hello?from=rose-vps")  # old token
        self.assertEqual(code, 401)
        code, _ = self.request(
            "GET", "/agent/hello?from=rose-vps", token=self.state["token"]
        )
        self.assertEqual(code, 200)

    def test_auth_failure_rate_limit_429(self):
        for _ in range(10):
            code, _ = self.request("GET", "/agent/hello", token="nope")
            self.assertEqual(code, 401)
        code, _ = self.request("GET", "/agent/hello", token="nope")
        self.assertEqual(code, 429)

    def test_non_agent_path_404_without_auth_leak(self):
        code, body = self.request("GET", "/api/state", token=None)
        self.assertEqual(code, 404)
        self.assert_no_token(body)


class TestProtocol(HttpFixture):
    def test_hello_shape_and_peer_event(self):
        code, body = self.request("GET", "/agent/hello?from=rose-vps")
        self.assertEqual(code, 200)
        self.assertEqual(body["name"], "Rose")
        self.assertEqual(body["protocol"], 1)
        self.assertIn("message", body["capabilities"])
        self.assert_no_token(body)
        self.assertTrue(
            any(e["kind"] == "connected" and e["peer"] == "rose-vps" for e in self.events)
        )
        peers = self.service.status()["peers"]
        self.assertEqual(peers[0]["name"], "rose-vps")
        self.assertEqual(peers[0]["lastAction"], "hello")

    def test_status_shape_blind(self):
        code, body = self.request("GET", "/agent/status?from=rose-vps")
        self.assertEqual(code, 200)
        self.assertEqual(body["state"], "idle")
        self.assert_no_token(body)

    def test_message_wait_returns_reply_and_routes_with_peer(self):
        code, body = self.request(
            "POST",
            "/agent/message",
            {"from": "rose-vps", "text": "status batao", "waitSeconds": 5},
        )
        self.assertEqual(code, 200)
        self.assertEqual(body["status"], "done")
        self.assertEqual(body["result"], "reply to rose-vps: status batao")
        self.assertEqual(self.calls, [("rose-vps", "status batao", "message")])
        self.assertTrue(any(e["kind"] == "message" for e in self.events))
        self.assert_no_token(body)

    def test_task_accepted_then_poll(self):
        code, body = self.request(
            "POST", "/agent/task", {"from": "mobile", "task": "screenshot lo"}
        )
        self.assertIn(code, (200, 202))
        self.assertTrue(body["accepted"])
        job_id = body["id"]
        deadline = time.time() + 5
        while time.time() < deadline:
            code, polled = self.request("GET", f"/agent/message/{job_id}?from=mobile")
            if polled["status"] == "done":
                break
            time.sleep(0.05)
        self.assertEqual(polled["status"], "done")
        self.assertEqual(self.calls[0][2], "task")

    def test_unknown_job_404(self):
        code, _ = self.request("GET", "/agent/message/nope123")
        self.assertEqual(code, 404)

    def test_empty_and_oversized_text_rejected(self):
        code, _ = self.request("POST", "/agent/message", {"from": "x", "text": "  "})
        self.assertEqual(code, 400)
        code, _ = self.request(
            "POST", "/agent/message", {"from": "x", "text": "a" * 4001}
        )
        self.assertEqual(code, 413)
        self.assertEqual(self.calls, [])

    def test_handler_error_reported_not_raised(self):
        def boom(peer, text, kind):
            raise RuntimeError("provider down")

        self.service._message_handler = boom
        code, body = self.request(
            "POST",
            "/agent/message",
            {"from": "rose-vps", "text": "hi", "waitSeconds": 5},
        )
        self.assertEqual(body["status"], "error")
        self.assertIn("provider down", body["error"])


class TestBindDecision(unittest.TestCase):
    def test_disabled_never_binds(self):
        service, state, _, _ = make_service(
            detector=lambda: {"available": True, "ip": "100.117.140.80",
                              "name": "xyz", "dnsName": "xyz.tail.ts.net"}
        )
        state["enabled"] = False
        status = service.sync()
        self.assertFalse(status["running"])
        self.assertEqual(status["url"], "")

    def test_no_tailscale_no_bind_with_reason(self):
        service, _, _, _ = make_service()  # detector: not available
        status = service.sync()
        self.assertFalse(status["running"])
        self.assertIn("Tailscale", status["error"])

    def test_no_token_no_bind(self):
        service, state, _, _ = make_service(
            detector=lambda: {"available": True, "ip": "100.117.140.80",
                              "name": "xyz", "dnsName": ""}
        )
        state["token"] = ""
        status = service.sync()
        self.assertFalse(status["running"])
        self.assertIn("token", status["error"])

    def test_lan_ip_from_detector_refused(self):
        # Even if detection somehow returned a LAN address, sync must
        # not bind it — tailnet range only.
        service, _, _, _ = make_service(
            detector=lambda: {"available": True, "ip": "192.168.1.50",
                              "name": "xyz", "dnsName": ""}
        )
        status = service.sync()
        self.assertFalse(status["running"])

    def test_status_never_contains_token(self):
        service, _, _, _ = make_service()
        self.assertNotIn(TOKEN, json.dumps(service.status()))
        self.assertTrue(service.status()["hasToken"])


class TestTailscaleParsing(unittest.TestCase):
    def test_is_tailscale_ip(self):
        self.assertTrue(is_tailscale_ip("100.117.140.80"))
        self.assertTrue(is_tailscale_ip("100.64.0.1"))
        self.assertFalse(is_tailscale_ip("100.128.0.1"))
        self.assertFalse(is_tailscale_ip("192.168.1.1"))
        self.assertFalse(is_tailscale_ip("127.0.0.1"))
        self.assertFalse(is_tailscale_ip("not-an-ip"))
        self.assertFalse(is_tailscale_ip(""))

    def test_parse_status_picks_tailnet_ipv4(self):
        parsed = parse_tailscale_status({
            "Self": {
                "HostName": "xyz",
                "DNSName": "xyz.tail1234.ts.net.",
                "TailscaleIPs": ["fd7a:115c:a1e0::1", "100.117.140.80"],
            }
        })
        self.assertTrue(parsed["available"])
        self.assertEqual(parsed["ip"], "100.117.140.80")
        self.assertEqual(parsed["name"], "xyz")
        self.assertEqual(parsed["dnsName"], "xyz.tail1234.ts.net")

    def test_parse_status_garbage(self):
        self.assertFalse(parse_tailscale_status(None)["available"])
        self.assertFalse(parse_tailscale_status({"Self": {}})["available"])

    def test_detect_missing_cli(self):
        def runner(*args, **kwargs):
            raise FileNotFoundError("tailscale")

        result = detect_tailscale(runner=runner)
        self.assertFalse(result["available"])
        self.assertIn("not installed", result["error"])


if __name__ == "__main__":
    unittest.main()
