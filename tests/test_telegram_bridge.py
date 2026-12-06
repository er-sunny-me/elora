import sys
import unittest
from pathlib import Path
from unittest.mock import MagicMock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.integrations.telegram_bridge import TelegramRemoteBridge, parse_chat_ids


class _FakeResponse:
    def __init__(self, payload, ok=True, status_code=200):
        self._payload = payload
        self.ok = ok
        self.status_code = status_code
        self.text = str(payload)

    def json(self):
        return self._payload


class TestTelegramBridge(unittest.TestCase):
    def test_parse_chat_ids_supports_negative_groups(self):
        ids = parse_chat_ids("12345, -1009988; 42 foo")
        self.assertEqual(ids, {"12345", "-1009988", "42"})

    def test_whitelist_blocks_unauthorized_and_routes_authorized(self):
        http = MagicMock()
        http.post.return_value = _FakeResponse({"ok": True, "result": {"message_id": 1}})

        prompts = []
        bridge = TelegramRemoteBridge(
            token_getter=lambda: "123:ABC",
            enabled_getter=lambda: True,
            allowed_chat_ids_getter=lambda: "777",
            on_prompt=lambda txt: prompts.append(txt) or f"Done: {txt}",
            on_status=lambda: "CPU 12%",
            on_screenshot=lambda: b"\xff\xd8fakejpeg",
            on_battle=lambda goal: f"Winner mercury for {goal}",
            http_session=http,
        )

        # Unauthorized chat is blocked cleanly
        r_bad = bridge.handle_update(
            {"update_id": 10, "message": {"chat": {"id": 999, "first_name": "Stranger"}, "text": "delete all files"}}
        )
        self.assertFalse(r_bad["ok"])
        self.assertTrue(r_bad["blocked"])
        self.assertEqual(prompts, [])

        # Authorized /status
        r_stat = bridge.handle_update(
            {"update_id": 11, "message": {"chat": {"id": 777, "first_name": "Owner"}, "text": "/status"}}
        )
        self.assertEqual(r_stat["action"], "status")

        # Authorized /screen sends photo
        r_scr = bridge.handle_update(
            {"update_id": 12, "message": {"chat": {"id": 777}, "text": "/screen"}}
        )
        self.assertEqual(r_scr["action"], "screen")
        called_urls = [c.args[0] for c in http.post.call_args_list]
        self.assertTrue(any(u.endswith("/sendPhoto") for u in called_urls))

        # Authorized prompt executes + sends screenshot when requested
        r_prompt = bridge.handle_update(
            {"update_id": 13, "message": {"chat": {"id": 777}, "text": "repo pull karke screenshot bhejo"}}
        )
        self.assertEqual(r_prompt["action"], "prompt")
        self.assertEqual(prompts, ["repo pull karke screenshot bhejo"])

        # Authorized /battle routes to multi_model battle
        r_bat = bridge.handle_update(
            {"update_id": 14, "message": {"chat": {"id": 777}, "text": "/battle sort fast"}}
        )
        self.assertEqual(r_bat["action"], "battle")


if __name__ == "__main__":
    unittest.main()
