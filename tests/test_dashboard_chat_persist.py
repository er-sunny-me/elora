"""Dashboard chat must survive a restart (asked 11 Dec 2026).

The website chat lived only in an in-memory deque, so every update
restart wiped the conversation from the dashboard. Entries now persist
to dashboard_chat.json on append (throttled, forced when streamed text
finalizes) and reload at boot.

src.app needs Windows deps to import, so these assert on its source.
"""

import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SOURCE = (ROOT / "src" / "app.py").read_text(encoding="utf-8")


def _method_body(name: str) -> str:
    match = re.search(rf"\n    def {name}\b.*?\n(?=\n    def |\Z)", SOURCE, re.S)
    assert match, f"method {name} not found"
    return match.group(0)


class TestDashboardChatPersistWiring(unittest.TestCase):
    def test_boot_restores_chat_log(self):
        self.assertIn("self._restore_chat_log()", SOURCE)

    def test_append_persists_chat_log(self):
        self.assertIn("_persist_chat_log()", _method_body("_append_log"))

    def test_stream_finalize_forces_persist(self):
        self.assertIn("_persist_chat_log(force=True)", _method_body("_reset_stream_logs"))

    def test_restore_advances_log_seq(self):
        self.assertIn("self._log_seq = max(", _method_body("_restore_chat_log"))


if __name__ == "__main__":
    unittest.main()
