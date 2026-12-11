"""Regression tests — self-update restart suicide + console-window spam.

Live failure 11 Dec 2026: restart.log showed "spawned replacement
pid=14764" and then silence; the agent never came back. Cause:
``_stop_running_instance`` used ``taskkill /F /T`` (tree kill) and the
replacement is a CHILD of the old instance, so it killed itself along
with its parent. Separately, every git/pip subprocess from pythonw
flashed a console window — an update check alone runs git ~5 times,
which the user saw as PowerShell spam.
"""

import re
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src.core import self_update

CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)


class TestNoWindowFlags(unittest.TestCase):
    def test_git_calls_hide_console_on_windows(self):
        done = subprocess.CompletedProcess(args=[], returncode=0, stdout="", stderr="")
        with mock.patch.object(self_update.sys, "platform", "win32"), mock.patch.object(
            self_update.subprocess, "run", return_value=done
        ) as run, mock.patch.object(
            self_update.subprocess, "CREATE_NO_WINDOW", CREATE_NO_WINDOW, create=True
        ):
            self_update._git(Path("."), "status")
        self.assertEqual(run.call_args.kwargs.get("creationflags"), CREATE_NO_WINDOW)

    def test_no_flags_off_windows(self):
        with mock.patch.object(self_update.sys, "platform", "linux"):
            self.assertEqual(self_update._no_window(), {})


class TestStopRunningInstanceSource(unittest.TestCase):
    """src.app needs Windows deps to import; assert on its source instead."""

    def test_taskkill_has_no_tree_flag(self):
        source = (ROOT / "src" / "app.py").read_text(encoding="utf-8")
        match = re.search(
            r"def _stop_running_instance.*?\n(?=\ndef |\Z)", source, re.S
        )
        self.assertIsNotNone(match)
        body = match.group(0)
        self.assertIn('"taskkill", "/F", "/PID"', body)
        self.assertNotIn('"/T"', body)
        self.assertIn("CREATE_NO_WINDOW", body)


if __name__ == "__main__":
    unittest.main()
