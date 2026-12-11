"""Dashboard conversation delete (frontend redesign, 11 Dec 2026).

The sidebar lists conversations (text sessions) with a trash icon.
Deleting one must remove the session file AND its dashboard chat
lines — otherwise the deleted chat keeps showing and re-persists.
Log entries are stamped with their sessionId; unstamped legacy
entries belong to "main". The purge rule is a pure helper so it is
testable without booting the Windows-flavoured backend.
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

APP_SOURCE = open(
    os.path.join(os.path.dirname(__file__), "..", "src", "app.py"),
    encoding="utf-8",
).read()


def _purge():
    # Importing src.app needs the full backend dependency stack; on a
    # bare Linux VM that can fail for unrelated Windows/audio deps.
    # The helper is small and self-contained, so exec just it.
    start = APP_SOURCE.index("def purge_session_log_entries")
    end = APP_SOURCE.index("\ndef ", start)
    namespace = {"DEFAULT_SESSION_ID": "main"}
    exec(APP_SOURCE[start:end], namespace)
    return namespace["purge_session_log_entries"]


class TestSessionRoutesExist(unittest.TestCase):
    def test_dashboard_session_endpoints(self):
        self.assertIn('path == "/api/sessions/new"', APP_SOURCE)
        self.assertIn('path == "/api/sessions/switch"', APP_SOURCE)
        self.assertIn('path.startswith("/api/sessions/")', APP_SOURCE)
        self.assertIn('path == "/api/update"', APP_SOURCE)

    def test_log_entries_stamped_with_session(self):
        self.assertIn('"sessionId": getattr(', APP_SOURCE)

    def test_delete_broadcasts_log_reset(self):
        self.assertIn('"type": "logs_reset"', APP_SOURCE)
        self.assertIn('"type": "sessions_changed"', APP_SOURCE)


class TestPurgeRule(unittest.TestCase):
    ENTRIES = [
        {"id": 1, "text": "legacy main line"},
        {"id": 2, "text": "main line", "sessionId": "main"},
        {"id": 3, "text": "other line", "sessionId": "s-other"},
    ]

    def test_delete_other_keeps_main_and_legacy(self):
        kept = _purge()(self.ENTRIES, "s-other")
        self.assertEqual(
            [e["text"] for e in kept], ["legacy main line", "main line"]
        )

    def test_delete_main_removes_legacy_and_main(self):
        kept = _purge()(self.ENTRIES, "main")
        self.assertEqual([e["text"] for e in kept], ["other line"])


if __name__ == "__main__":
    unittest.main()
