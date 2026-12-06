"""Session auto-reset modes (Run 77, NEW MANDATE — OpenClaw session.reset).

OpenClaw's idea, in Elora's own Python: ``session.reset`` (``docs/
reference/session-management-compaction/schema.md`` + ``src/config/
sessions/reset-policy.ts`` in the local OpenClaw clone, MIT-licensed)
rolls a session over to a fresh ``sessionId`` on the next user message
after a daily local-hour boundary (default 04:00) or an idle window —
whichever went stale first. Elora's version, adapted to Elora's own
architecture (from-scratch Python, no OpenClaw code copied):

- The decision is one pure function, ``evaluate_session_reset`` in
  ``src/intelligence/session_store.py``, over the stored session's
  ``createdAt`` (session start) and ``updatedAt`` (last user
  interaction — Elora only persists on user turns, so no system event
  can extend freshness, which is OpenClaw's rule too).
- The backend checks it only on a user message, before the turn is
  processed (dashboard Mercury/provider path, Telegram prompts) — the
  old session is saved, not deleted, and a ``session:new`` hook fires
  with ``resetReason`` (``"daily"`` / ``"idle"``), exactly like an
  explicit ``/new``.
- ``"manual"`` (OpenClaw's ``"none"``) is the default: never reset.

This file tests the pure decision (fixed local datetimes, so the
daily boundary is deterministic), the settings parsing, and the
backend wiring (rollover on stale sessions, old session preserved,
hook payload, snapshot fields, Telegram prompt path).
"""
import json
import os
import sys
import tempfile
import time
import types
import unittest
from datetime import datetime, timedelta
from unittest.mock import MagicMock, patch

from src.intelligence.session_store import (
    TextSessionStore,
    evaluate_session_reset,
)


def _ts(year, month, day, hour, minute=0):
    """Epoch seconds for a local datetime (same local tz the decision
    function uses, so the boundary math is deterministic)."""
    return datetime(year, month, day, hour, minute).timestamp()


def _boundary(now_ts, hour=4):
    """The most recent daily boundary at or before ``now_ts``."""
    local_now = datetime.fromtimestamp(now_ts)
    boundary = local_now.replace(hour=hour, minute=0, second=0, microsecond=0)
    if local_now < boundary:
        boundary = boundary - timedelta(days=1)
    return boundary.timestamp()


class TestEvaluateSessionReset(unittest.TestCase):
    def test_manual_never_resets(self):
        now = _ts(2026, 12, 7, 10)
        old = _ts(2026, 12, 1, 3)
        for mode in ("manual", "none", "bogus", None, "", "MANUAL"):
            self.assertIsNone(
                evaluate_session_reset(old, old, mode, 4, 60, now), mode
            )

    def test_daily_stale_when_started_before_todays_boundary(self):
        now = _ts(2026, 12, 7, 10)  # boundary today 04:00
        self.assertEqual(
            evaluate_session_reset(_ts(2026, 12, 7, 3), _ts(2026, 12, 7, 3),
                                   "daily", 4, 0, now),
            "daily",
        )

    def test_daily_fresh_when_started_after_boundary(self):
        now = _ts(2026, 12, 7, 10)  # boundary today 04:00
        self.assertIsNone(
            evaluate_session_reset(_ts(2026, 12, 7, 5), _ts(2026, 12, 7, 9),
                                   "daily", 4, 0, now)
        )

    def test_daily_before_todays_boundary_uses_yesterdays(self):
        # 03:00 today: most recent boundary is yesterday 04:00.
        now = _ts(2026, 12, 7, 3)
        # Started yesterday 10:00 — after yesterday's boundary: fresh.
        self.assertIsNone(
            evaluate_session_reset(_ts(2026, 12, 6, 10), _ts(2026, 12, 6, 10),
                                   "daily", 4, 0, now)
        )
        # Started yesterday 03:00 — before yesterday's boundary: stale.
        self.assertEqual(
            evaluate_session_reset(_ts(2026, 12, 6, 3), _ts(2026, 12, 6, 3),
                                   "daily", 4, 0, now),
            "daily",
        )

    def test_daily_custom_at_hour(self):
        now = _ts(2026, 12, 7, 23)  # boundary today 22:00
        self.assertEqual(
            evaluate_session_reset(_ts(2026, 12, 7, 21), _ts(2026, 12, 7, 21),
                                   "daily", 22, 0, now),
            "daily",
        )
        self.assertIsNone(
            evaluate_session_reset(_ts(2026, 12, 7, 22, 30), _ts(2026, 12, 7, 22, 30),
                                   "daily", 22, 0, now)
        )

    def test_daily_at_hour_clamped_and_garbage_falls_back_to_4(self):
        now = _ts(2026, 12, 7, 10)
        # Garbage at_hour falls back to 4 — a 03:00 start today is
        # before today's 04:00 boundary: stale.
        self.assertEqual(
            evaluate_session_reset(_ts(2026, 12, 7, 3), _ts(2026, 12, 7, 3),
                                   "daily", "garbage", 0, now),
            "daily",
        )
        # at_hour 25 clamps to 23 — the most recent boundary is
        # yesterday 23:00, so a 22:00 start yesterday is stale while
        # a 03:00 start today is fresh.
        self.assertEqual(
            evaluate_session_reset(_ts(2026, 12, 6, 22), _ts(2026, 12, 6, 22),
                                   "daily", 25, 0, now),
            "daily",
        )
        self.assertIsNone(
            evaluate_session_reset(_ts(2026, 12, 7, 3), _ts(2026, 12, 7, 3),
                                   "daily", 25, 0, now)
        )

    def test_idle_stale_past_the_window(self):
        now = _ts(2026, 12, 7, 10)
        self.assertEqual(
            evaluate_session_reset(_ts(2026, 12, 7, 8), _ts(2026, 12, 7, 8, 59),
                                   "idle", 4, 60, now),
            "idle",
        )

    def test_idle_fresh_inside_the_window(self):
        now = _ts(2026, 12, 7, 10)
        self.assertIsNone(
            evaluate_session_reset(_ts(2026, 12, 7, 8), _ts(2026, 12, 7, 9, 30),
                                   "idle", 4, 60, now)
        )

    def test_idle_exactly_at_expiry_is_not_stale(self):
        # OpenClaw: stale only when now is strictly past the expiry.
        now = _ts(2026, 12, 7, 10)
        self.assertIsNone(
            evaluate_session_reset(_ts(2026, 12, 7, 8), _ts(2026, 12, 7, 9),
                                   "idle", 4, 60, now)
        )

    def test_idle_window_zero_disables_the_check(self):
        now = _ts(2026, 12, 7, 10)
        self.assertIsNone(
            evaluate_session_reset(_ts(2026, 12, 1, 8), _ts(2026, 12, 1, 8),
                                   "idle", 4, 0, now)
        )

    def test_idle_also_applies_in_daily_mode_when_configured(self):
        # OpenClaw: daily + idle both configured — whichever first wins.
        now = _ts(2026, 12, 7, 10)
        self.assertEqual(
            evaluate_session_reset(_ts(2026, 12, 7, 5), _ts(2026, 12, 7, 8),
                                   "daily", 4, 60, now),
            "idle",
        )

    def test_both_stale_earlier_expiry_wins(self):
        # Daily boundary today 04:00; idle expiry 13:00 today — daily
        # went stale first.
        now = _ts(2026, 12, 7, 14)
        self.assertEqual(
            evaluate_session_reset(_ts(2026, 12, 6, 3), _ts(2026, 12, 7, 3),
                                   "daily", 4, 600, now),
            "daily",
        )
        # Idle expiry yesterday 04:30; daily boundary today 04:00 —
        # idle went stale first.
        now = _ts(2026, 12, 7, 10)
        self.assertEqual(
            evaluate_session_reset(_ts(2026, 12, 6, 3), _ts(2026, 12, 6, 3, 30),
                                   "daily", 4, 60, now),
            "idle",
        )

    def test_both_stale_tie_goes_to_daily(self):
        # Idle expiry == daily boundary (today 04:00): tie → daily,
        # as in OpenClaw's ``<=``.
        now = _ts(2026, 12, 7, 10)
        self.assertEqual(
            evaluate_session_reset(_ts(2026, 12, 6, 3), _ts(2026, 12, 7, 3),
                                   "daily", 4, 60, now),
            "daily",
        )

    def test_unusable_timestamps_never_reset(self):
        now = _ts(2026, 12, 7, 10)
        for created, updated in (
            (None, None), ("junk", "junk"), (0, 0), (-5, -5),
            (None, "junk"), ("junk", None),
        ):
            self.assertIsNone(
                evaluate_session_reset(created, updated, "daily", 4, 60, now),
                (created, updated),
            )

    def test_missing_start_falls_back_to_last_interaction(self):
        now = _ts(2026, 12, 7, 10)
        self.assertEqual(
            evaluate_session_reset(None, _ts(2026, 12, 7, 8), "idle", 4, 60, now),
            "idle",
        )
        self.assertEqual(
            evaluate_session_reset(None, _ts(2026, 12, 6, 3), "daily", 4, 0, now),
            "daily",
        )

    def test_missing_last_interaction_falls_back_to_start(self):
        now = _ts(2026, 12, 7, 10)
        self.assertEqual(
            evaluate_session_reset(_ts(2026, 12, 7, 8), None, "idle", 4, 60, now),
            "idle",
        )


class TestResetSettingsParsing(unittest.TestCase):
    def test_from_dict_normalises_mode_and_clamps(self):
        from src.voice.gemini_live import PcSettings

        s = PcSettings.from_dict(
            {
                "session_reset_mode": "DAILY",
                "session_reset_at_hour": 25,
                "session_reset_idle_minutes": 90,
            }
        )
        self.assertEqual(s.session_reset_mode, "daily")
        self.assertEqual(s.session_reset_at_hour, 23)
        self.assertEqual(s.session_reset_idle_minutes, 90)
        s = PcSettings.from_dict({"session_reset_mode": "bogus"})
        self.assertEqual(s.session_reset_mode, "manual")
        s = PcSettings.from_dict(
            {"session_reset_mode": "idle", "session_reset_idle_minutes": -5}
        )
        self.assertEqual(s.session_reset_idle_minutes, 0)

    def test_defaults_are_manual_with_openclaw_defaults(self):
        from src.voice.gemini_live import PcSettings

        s = PcSettings()
        self.assertEqual(s.session_reset_mode, "manual")
        self.assertEqual(s.session_reset_at_hour, 4)
        self.assertEqual(s.session_reset_idle_minutes, 0)


def _install_fake_sounddevice():
    stub = types.ModuleType("sounddevice")
    stub.query_hostapis = lambda: [
        {"name": "Windows WASAPI", "default_input_device": 0,
         "default_output_device": 1}
    ]
    stub.query_devices = lambda: []

    class _Stream:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def start(self):
            pass

        def stop(self):
            pass

        def close(self):
            pass

    stub.InputStream = _Stream
    stub.OutputStream = _Stream
    sys.modules["sounddevice"] = stub
    return stub


def setUpModule():
    for name in ("src.app", "src.voice.audio_engine", "app", "audio_engine"):
        sys.modules.pop(name, None)
    _install_fake_sounddevice()


def tearDownModule():
    for name in ("src.app", "src.voice.audio_engine", "app", "audio_engine", "sounddevice"):
        sys.modules.pop(name, None)


class _FakeWakeDetector:
    def __init__(self):
        self.trigger = None
        self.threshold = 0.45
        self.mode = "both"
        self.confirm_ramp = 0.15
        self.multi_align = True
        self.reset_calls = 0

    def feed_pcm16k(self, pcm):
        return None

    def reset(self):
        self.reset_calls += 1

    def is_available(self):
        return True

    def set_multi_align(self, enabled):
        self.multi_align = enabled


class TestBackendAutoReset(unittest.TestCase):
    """Boot restores main; a stale session rolls over on the next user
    message; the old session stays resumable; the hook says why."""

    def _make_backend(self):
        self._env_patch = patch("src.voice.gemini_live.get_env_overrides", return_value={})
        self._env_patch.start()
        self._patchers.append(self._env_patch)
        self._app_env_patch = patch("src.app.get_env_overrides", return_value={})
        self._app_env_patch.start()
        self._patchers.append(self._app_env_patch)
        from src.app import RosePcBackend

        directory = os.path.join(self.tmp.name, "text-sessions")
        legacy_path = os.path.join(self.tmp.name, "text-session.json")

        def _store_factory(*a, **k):
            return TextSessionStore(directory=directory, legacy_path=legacy_path)

        self._store_patch = patch("src.app.TextSessionStore", _store_factory)
        self._store_patch.start()
        self._patchers.append(self._store_patch)
        backend = RosePcBackend(http_port=18793, ws_port=18794)
        backend._refresh_env_settings = lambda: None  # keep test api key
        backend.settings.api_key = "test-key"
        backend.settings.inception_api_key = "test-inception-key"
        backend.settings.use_inception_for_non_voice = True
        backend._broadcast = lambda msg: None
        backend._broadcast_state = lambda: None
        backend._append_log = lambda who, text, kind="chat": None
        backend.wake_detector = _FakeWakeDetector()
        return backend

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.backend = None
        self._patchers = []

    def tearDown(self):
        if self.backend is not None:
            try:
                self.backend.stop_all()
            except Exception:
                pass
        for patcher in reversed(self._patchers):
            patcher.stop()
        self.tmp.cleanup()

    def _seed_main_session(self, created_offset_s, updated_offset_s):
        """Save a main session, then rewrite its timestamps on disk so
        it looks ``created_offset_s`` / ``updated_offset_s`` old."""
        b = self.backend
        b._append_text_history("hello rose", "hello X")
        b._persist_text_session()
        path = os.path.join(self.tmp.name, "text-sessions", "text-session-main.json")
        with open(path, "r", encoding="utf-8") as f:
            payload = json.load(f)
        now = time.time()
        payload["createdAt"] = now - created_offset_s
        payload["updatedAt"] = now - updated_offset_s
        with open(path, "w", encoding="utf-8") as f:
            json.dump(payload, f)
        return payload

    def _hook_calls(self):
        b = self.backend
        calls = []
        orig = b._dispatch_hook
        b._dispatch_hook = lambda event, payload, **kw: (
            calls.append((event, payload)), orig(event, payload, **kw)
        )
        return calls

    def test_daily_rollover_on_stale_session(self):
        self.backend = self._make_backend()
        b = self.backend
        self._seed_main_session(created_offset_s=2 * 86400, updated_offset_s=3600)
        b.settings.session_reset_mode = "daily"
        calls = self._hook_calls()
        res = b._maybe_rollover_text_session()
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["resetReason"], "daily")
        self.assertNotEqual(res["sessionId"], "main")
        self.assertEqual(res["previousSessionId"], "main")
        self.assertEqual(b._active_text_session_id, res["sessionId"])
        self.assertEqual(b._text_history, [])
        # Old session preserved on disk with its history.
        old = b._session_store.load("main")
        self.assertEqual(len(old["history"]), 2)
        # session:new hook fired with the reason.
        new_calls = [p for ev, p in calls if ev == "session:new"]
        self.assertEqual(len(new_calls), 1)
        self.assertEqual(new_calls[0]["resetReason"], "daily")
        self.assertEqual(new_calls[0]["previousSessionId"], "main")
        # And the new session is listed, newest first, marked active.
        listed = b.list_text_sessions()
        self.assertTrue(listed["ok"])
        self.assertEqual(listed["activeSessionId"], res["sessionId"])
        self.assertEqual(
            [s["sessionId"] for s in listed["sessions"]],
            [res["sessionId"], "main"],
        )
        self.assertTrue(listed["sessions"][0]["active"])
        self.assertFalse(listed["sessions"][1]["active"])

    def test_idle_rollover_on_stale_session(self):
        self.backend = self._make_backend()
        b = self.backend
        self._seed_main_session(created_offset_s=3600, updated_offset_s=2 * 3600)
        b.settings.session_reset_mode = "idle"
        b.settings.session_reset_idle_minutes = 60
        res = b._maybe_rollover_text_session()
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["resetReason"], "idle")
        self.assertNotEqual(res["sessionId"], "main")

    def test_manual_mode_never_rolls_over(self):
        self.backend = self._make_backend()
        b = self.backend
        self._seed_main_session(created_offset_s=2 * 86400, updated_offset_s=2 * 86400)
        b.settings.session_reset_mode = "manual"
        b.settings.session_reset_idle_minutes = 60
        self.assertIsNone(b._maybe_rollover_text_session())
        self.assertEqual(b._active_text_session_id, "main")
        self.assertEqual(len(b._text_history), 2)

    def test_fresh_session_does_not_roll_over(self):
        self.backend = self._make_backend()
        b = self.backend
        self._seed_main_session(created_offset_s=60, updated_offset_s=60)
        b.settings.session_reset_mode = "daily"
        b.settings.session_reset_idle_minutes = 60
        self.assertIsNone(b._maybe_rollover_text_session())
        self.assertEqual(b._active_text_session_id, "main")

    def test_no_session_file_means_no_rollover(self):
        self.backend = self._make_backend()
        b = self.backend
        b.settings.session_reset_mode = "daily"
        self.assertIsNone(b._maybe_rollover_text_session())
        self.assertEqual(b._active_text_session_id, "main")

    def test_send_text_rolls_over_before_the_mercury_task(self):
        self.backend = self._make_backend()
        b = self.backend
        self._seed_main_session(created_offset_s=2 * 86400, updated_offset_s=3600)
        b.settings.session_reset_mode = "daily"
        ran = []
        b._run_inception_task = lambda text: ran.append(text) or {"ok": True}
        res = b.send_text("hello again")
        self.assertTrue(res["ok"], res)
        self.assertEqual(ran, ["hello again"])
        self.assertNotEqual(b._active_text_session_id, "main")

    def test_send_text_fresh_session_goes_straight_to_mercury(self):
        self.backend = self._make_backend()
        b = self.backend
        self._seed_main_session(created_offset_s=60, updated_offset_s=60)
        b.settings.session_reset_mode = "daily"
        ran = []
        b._run_inception_task = lambda text: ran.append(text) or {"ok": True}
        res = b.send_text("hello again")
        self.assertTrue(res["ok"], res)
        self.assertEqual(b._active_text_session_id, "main")

    def test_telegram_prompt_rolls_over_first(self):
        self.backend = self._make_backend()
        b = self.backend
        self._seed_main_session(created_offset_s=2 * 86400, updated_offset_s=3600)
        b.settings.session_reset_mode = "daily"
        b.settings.inception_api_key = ""
        b.multi_agent = MagicMock()
        b.multi_agent.run.return_value = {
            "status": "ok",
            "result": {"voiceSummary": "done"},
        }
        calls = []

        orig_rollover = b._maybe_rollover_text_session
        b._maybe_rollover_text_session = lambda: (
            calls.append("rollover"), orig_rollover()
        )
        reply = b._telegram_execute_prompt("do the thing")
        self.assertEqual(calls, ["rollover"])
        self.assertEqual(reply, "done")
        self.assertNotEqual(b._active_text_session_id, "main")

    def test_snapshot_carries_reset_config(self):
        self.backend = self._make_backend()
        b = self.backend
        b.settings.session_reset_mode = "idle"
        b.settings.session_reset_at_hour = 6
        b.settings.session_reset_idle_minutes = 90
        snap = b.get_snapshot()
        self.assertEqual(snap["textSession"]["resetMode"], "idle")
        self.assertEqual(snap["textSession"]["resetAtHour"], 6)
        self.assertEqual(snap["textSession"]["resetIdleMinutes"], 90)

    def test_explicit_new_has_no_reset_reason(self):
        self.backend = self._make_backend()
        b = self.backend
        calls = self._hook_calls()
        res = b.new_text_session()
        self.assertTrue(res["ok"], res)
        self.assertNotIn("resetReason", res)
        new_calls = [p for ev, p in calls if ev == "session:new"]
        self.assertEqual(len(new_calls), 1)
        self.assertNotIn("resetReason", new_calls[0])


if __name__ == "__main__":
    unittest.main()
