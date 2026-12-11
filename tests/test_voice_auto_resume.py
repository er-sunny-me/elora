"""Voice auto-resume after restart (asked 11 Dec 2026).

If voice was ON when the process died (self-update restart kills the old
instance), the next boot must bring voice back by itself. An explicit
stop/quit clears the flag so a deliberate stop stays stopped.

src.app needs Windows deps to import, so these assert on its source —
the wiring points are what regressed before (features existing but
never being invoked).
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


class TestVoiceAutoResumeWiring(unittest.TestCase):
    def test_session_start_sets_resume_flag(self):
        self.assertIn("_set_voice_resume(True)", _method_body("_start_session_locked"))

    def test_explicit_stop_clears_resume_flag(self):
        self.assertIn("_set_voice_resume(False)", _method_body("stop_session"))

    def test_boot_checks_resume_flag(self):
        self.assertIn("_maybe_auto_resume_voice()", _method_body("start_background_workers"))

    def test_resume_uses_pc_audio_and_clears_on_failure(self):
        body = _method_body("_maybe_auto_resume_voice")
        self.assertIn("start_session(allow_pc_audio=True)", body)
        self.assertIn("_set_voice_resume(False)", body)


if __name__ == "__main__":
    unittest.main()
