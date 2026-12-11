"""Regression tests — duplicate floating Rose after restart.

Live failure 11 Dec 2026: two identical HUD mascots side by side. The
widget is a child process of the backend; self-update restart kills the
old backend (single PID, no tree kill since the restart-suicide fix),
orphaning its widget, and the new backend spawns a second one. The
widget now exits when its backend pid changes or vanishes, and a fresh
backend sweeps orphan widgets before showing its own.
"""

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src.integrations.desktop_hud import hud_watchdog_decision


class TestHudWatchdogDecision(unittest.TestCase):
    def test_adopts_first_backend_pid(self):
        self.assertEqual(hud_watchdog_decision(None, 10188, 0.0), "adopt")

    def test_stays_with_same_backend(self):
        self.assertEqual(hud_watchdog_decision(10188, 10188, 0.0), "stay")

    def test_exits_when_new_backend_takes_over(self):
        self.assertEqual(hud_watchdog_decision(10188, 14764, 0.0), "exit")

    def test_stays_during_restart_gap(self):
        # Health unreachable for a few seconds mid-restart: don't die yet.
        self.assertEqual(hud_watchdog_decision(10188, None, 10.0), "stay")

    def test_exits_when_backend_gone_past_grace(self):
        self.assertEqual(hud_watchdog_decision(10188, None, 26.0), "exit")

    def test_orphan_never_reachable_exits(self):
        self.assertEqual(hud_watchdog_decision(None, None, 26.0), "exit")


if __name__ == "__main__":
    unittest.main()
