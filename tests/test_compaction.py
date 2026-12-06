"""Context compaction (Run 72, NEW MANDATE — OpenClaw session compaction).

OpenClaw's idea, in Elora's own Python: when the text-mode history
(``RosePcBackend._text_history``) grows past an estimated-token budget,
the older turns are replaced by one checkpoint summary, the recent
messages stay verbatim, and ``session:compact:before`` /
``session:compact:after`` hook events fire. A failed summarizer falls
back to an extractive summary and marks the checkpoint degraded — the
turn continues, exactly like OpenClaw's "fails and the request still
fits" rule.

This file tests the compactor pure (no model, no backend) and the
backend wiring through a real ``RosePcBackend`` on the same
fake-``sounddevice`` harness as tests/test_hooks.py.
"""
import os
import sys
import tempfile
import time
import types
import unittest
from unittest.mock import patch

from src.intelligence.compaction import (
    DEFAULT_KEEP_RECENT_MESSAGES,
    TranscriptCompactor,
    estimate_tokens,
)
from src.intelligence.hooks import HookRegistry
from src.intelligence.session_store import TextSessionStore


def _msg(role, text):
    return {"role": role, "content": text}


def _history(n_exchanges, chars_each=100):
    out = []
    for i in range(n_exchanges):
        out.append(_msg("user", f"user turn {i} " + "u" * chars_each))
        out.append(_msg("assistant", f"assistant turn {i} " + "a" * chars_each))
    return out


def _summarizer_factory(seen, reply="SUMMARY: decisions and tasks."):
    def summarizer(previous_summary, dropped):
        seen.append((previous_summary, list(dropped)))
        return reply

    return summarizer


class TestEstimateTokens(unittest.TestCase):
    def test_convention(self):
        self.assertEqual(estimate_tokens(""), 0)
        self.assertEqual(estimate_tokens("abcd"), 1)
        self.assertEqual(estimate_tokens("abcdefgh"), 2)
        self.assertEqual(estimate_tokens("x" * 100), 25)


class TestCompactorBasics(unittest.TestCase):
    def test_constructor_rejects_bad_config(self):
        with self.assertRaises(ValueError):
            TranscriptCompactor(max_history_tokens=0)
        with self.assertRaises(ValueError):
            TranscriptCompactor(keep_recent_messages=1)
        with self.assertRaises(ValueError):
            TranscriptCompactor(max_summary_chars=0)

    def test_needs_compaction_thresholds(self):
        c = TranscriptCompactor(max_history_tokens=100, keep_recent_messages=4)
        short = _history(2, chars_each=10)  # ~40 tokens
        self.assertFalse(c.needs_compaction(short))
        long_hist = _history(4, chars_each=100)  # ~400 tokens
        self.assertTrue(c.needs_compaction(long_hist))

    def test_recent_window_alone_never_triggers(self):
        # 4 messages, each enormous: over budget, but nothing is old
        # enough to compact — the recent window is never dropped.
        c = TranscriptCompactor(max_history_tokens=100, keep_recent_messages=4)
        huge = _history(2, chars_each=10000)
        self.assertFalse(c.needs_compaction(huge))
        outcome = c.compact(huge, _summarizer_factory([]))
        self.assertFalse(outcome["compacted"])
        self.assertEqual(outcome["history"], huge)
        self.assertEqual(c.compactions, 0)

    def test_empty_history_is_a_noop(self):
        c = TranscriptCompactor()
        self.assertFalse(c.needs_compaction([]))
        outcome = c.compact([], _summarizer_factory([]))
        self.assertFalse(outcome["compacted"])
        self.assertEqual(outcome["history"], [])
        self.assertEqual(c.get_stats()["compactions"], 0)


class TestCompact(unittest.TestCase):
    def test_keeps_recent_verbatim_and_summarizes_old(self):
        c = TranscriptCompactor(max_history_tokens=100, keep_recent_messages=4)
        hist = _history(4, chars_each=100)
        seen = []
        outcome = c.compact(hist, _summarizer_factory(seen))
        self.assertTrue(outcome["compacted"])
        self.assertEqual(outcome["keptMessages"], 4)
        self.assertEqual(outcome["droppedMessages"], 4)
        self.assertEqual(outcome["history"], hist[-4:])
        self.assertEqual(c.summary, "SUMMARY: decisions and tasks.")
        self.assertFalse(outcome["qualityDegraded"])
        self.assertEqual(c.compactions, 1)
        self.assertGreater(outcome["tokensSaved"], 0)
        self.assertLess(outcome["tokensAfter"], outcome["tokensBefore"])
        # The summarizer got exactly the dropped turns, no previous summary.
        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0][0], "")
        self.assertEqual(seen[0][1], hist[:4])

    def test_second_compaction_chains_previous_summary(self):
        c = TranscriptCompactor(max_history_tokens=100, keep_recent_messages=4)
        seen = []
        first = _history(4, chars_each=100)
        c.compact(first, _summarizer_factory(seen, reply="FIRST SUMMARY"))
        second = c.compact(
            _history(4, chars_each=100),
            _summarizer_factory(seen, reply="SECOND SUMMARY"),
        )
        self.assertTrue(second["compacted"])
        self.assertEqual(c.summary, "SECOND SUMMARY")
        # The second summarizer saw the first checkpoint as its previous summary.
        self.assertEqual(seen[1][0], "FIRST SUMMARY")
        self.assertEqual(c.compactions, 2)

    def test_long_summary_is_capped(self):
        c = TranscriptCompactor(
            max_history_tokens=100, keep_recent_messages=4, max_summary_chars=50
        )
        outcome = c.compact(
            _history(4, chars_each=100),
            _summarizer_factory([], reply="x" * 500),
        )
        self.assertTrue(outcome["compacted"])
        self.assertLessEqual(len(c.summary), 50)

    def test_stats(self):
        c = TranscriptCompactor(max_history_tokens=100, keep_recent_messages=4)
        c.compact(_history(4, chars_each=100), _summarizer_factory([]))
        stats = c.get_stats()
        self.assertEqual(stats["compactions"], 1)
        self.assertFalse(stats["qualityDegraded"])
        self.assertGreater(stats["summaryChars"], 0)
        self.assertGreater(stats["tokensSavedTotal"], 0)
        self.assertIsNotNone(stats["lastCompactedAt"])


class TestCompactDegraded(unittest.TestCase):
    def test_raising_summarizer_falls_back_extractive(self):
        c = TranscriptCompactor(max_history_tokens=100, keep_recent_messages=4)
        hist = _history(3, chars_each=100)

        def boom(previous_summary, dropped):
            raise RuntimeError("model down")

        outcome = c.compact(hist, boom)
        self.assertTrue(outcome["compacted"])
        self.assertEqual(outcome["reason"], "degraded")
        self.assertTrue(outcome["qualityDegraded"])
        self.assertTrue(c.quality_degraded)
        # Kept tail intact, dropped turns reduced to first lines.
        self.assertEqual(outcome["history"], hist[-4:])
        self.assertIn("Degraded compaction", c.summary)
        self.assertIn("user turn 0", c.summary)
        self.assertIn("assistant turn 0", c.summary)
        self.assertEqual(c.compactions, 1)

    def test_empty_summarizer_reply_falls_back_extractive(self):
        c = TranscriptCompactor(max_history_tokens=100, keep_recent_messages=4)
        outcome = c.compact(_history(3, chars_each=100), lambda p, d: "   ")
        self.assertTrue(outcome["compacted"])
        self.assertTrue(outcome["qualityDegraded"])

    def test_extractive_fallback_truncates_huge_lines(self):
        c = TranscriptCompactor(max_history_tokens=100, keep_recent_messages=4)
        hist = [_msg("user", "word " + "z" * 5000), _msg("assistant", "ok"),
                _msg("user", "next"), _msg("assistant", "fine"),
                _msg("user", "last"), _msg("assistant", "done")]
        outcome = c.compact(hist, lambda p, d: (_ for _ in ()).throw(RuntimeError("x")))
        self.assertTrue(outcome["compacted"])
        self.assertLessEqual(len(c.summary), 2000 + 100)


class TestReplayMessages(unittest.TestCase):
    def test_no_summary_returns_history_copy(self):
        c = TranscriptCompactor()
        hist = _history(2)
        replayed = c.replay_messages(hist)
        self.assertEqual(replayed, hist)
        self.assertIsNot(replayed, hist)

    def test_summary_becomes_a_user_assistant_pair(self):
        c = TranscriptCompactor(max_history_tokens=100, keep_recent_messages=4)
        c.compact(_history(4, chars_each=100), _summarizer_factory([]))
        kept = _history(2, chars_each=10)
        replayed = c.replay_messages(kept)
        self.assertEqual(len(replayed), 2 + len(kept))
        self.assertEqual(replayed[0]["role"], "user")
        self.assertIn("Earlier conversation", replayed[0]["content"])
        self.assertIn("SUMMARY: decisions", replayed[0]["content"])
        self.assertEqual(replayed[1]["role"], "assistant")
        self.assertEqual(replayed[2:], kept)


# ---------------------------------------------------------------------------
# backend wiring: Mercury (and Telegram) request boundaries compact first
# ---------------------------------------------------------------------------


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


class TestBackendCompactionWiring(unittest.TestCase):
    """Mercury/Telegram request boundaries compact the shared text
    history first, fire the two hook events, and never let a compaction
    failure break the turn."""

    def setUp(self):
        self._env_patch = patch("src.voice.gemini_live.get_env_overrides", return_value={})
        self._env_patch.start()
        self._app_env_patch = patch("src.app.get_env_overrides", return_value={})
        self._app_env_patch.start()
        from src.app import RosePcBackend

        # Session persistence (Run 73) must not leak between tests:
        # point the store at a scratch file, so a previous test's
        # saved history/checkpoint can never restore into this backend
        # and change the exact prior_history these tests assert on.
        self._session_tmp = tempfile.TemporaryDirectory()
        self._store_patch = patch(
            "src.app.TextSessionStore",
            lambda *a, **k: TextSessionStore(
                path=os.path.join(self._session_tmp.name, "text-session.json")
            ),
        )
        self._store_patch.start()

        self.backend = RosePcBackend(http_port=18787, ws_port=18788)
        self.b = self.backend
        self.b._refresh_env_settings = lambda: None  # keep test api key
        self.b.settings.api_key = "test-key"
        self.b.settings.inception_api_key = "test-key"
        self.b.settings.use_inception_for_non_voice = True
        self.broadcasts = []
        self.b._broadcast = lambda msg: self.broadcasts.append(msg)
        self.b._broadcast_state = lambda: self.broadcasts.append({"type": "state"})
        self.b._append_log = lambda who, text, kind="chat": None
        self.b._build_agent_context = lambda *a, **k: ""
        self.b._record_exchange = lambda *a, **k: None
        self.b._publish_tasks = lambda: None
        self.b.memory_store.create_task = lambda text: 1
        self.b.memory_store.update_task = lambda *a, **k: None
        self.b.memory_store.add_task_step = lambda *a, **k: None
        self.b.intelligence.observe = lambda *a, **k: {}
        self.b.controller.get_tool_declarations = lambda: []
        self.b.wake_detector = _FakeWakeDetector()

        # Recording registry replaces the boot-discovered one (so no
        # test ever writes into the repo's logs/).
        self.tmp = tempfile.TemporaryDirectory()
        self.events = []
        self.reg = HookRegistry(dirs=[], log_dir=self.tmp.name)
        for ev in ("session:compact:before", "session:compact:after"):
            self.reg.register(
                "rec-" + ev.replace(":", "-"), [ev],
                lambda e, p, _ev=ev: self.events.append((e, dict(p))),
            )
        self.b.hooks = self.reg

        # Fake Inception: summary calls and chat calls are told apart by
        # the prompt, like the real client would be.
        self.run_calls = []
        self.summary_calls = []
        self.summary_reply = "SUMMARY: user picked Chrome; install pending."
        self.summary_raises = False

        def fake_run_task(*args, **kwargs):
            prompt = kwargs.get("user_prompt", "")
            if prompt.startswith("Summarize this earlier conversation"):
                self.summary_calls.append(prompt)
                if self.summary_raises:
                    raise RuntimeError("model down")
                return self.summary_reply
            self.run_calls.append(dict(kwargs))
            return "canned reply"

        self._run_patch = patch.object(
            self.b.inception_client, "run_task", fake_run_task
        )
        self._run_patch.start()

    def tearDown(self):
        try:
            self.backend.stop_all()
        except Exception:
            pass
        self._run_patch.stop()
        self._env_patch.stop()
        self._app_env_patch.stop()
        self._store_patch.stop()
        self.tmp.cleanup()
        self._session_tmp.cleanup()

    def _wait_until(self, cond, timeout=5.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if cond():
                return True
            time.sleep(0.02)
        return bool(cond())

    def _seed_long_history(self, exchanges=4, chars_each=5000):
        self.b._text_history = _history(exchanges, chars_each=chars_each)

    def test_mercury_compacts_before_request(self):
        self._seed_long_history()  # 8 msgs x ~5000 chars ~ 10k tokens > 8000
        res = self.b._run_inception_task("open Chrome")
        self.assertTrue(res["ok"], res)
        done = self._wait_until(lambda: self.b._task_cancel is None)
        self.assertTrue(done, "Mercury worker did not finish")
        self.assertEqual(len(self.summary_calls), 1)
        self.assertEqual(len(self.run_calls), 1)
        prior = self.run_calls[0]["prior_history"]
        # Checkpoint pair first, then the 4 kept messages verbatim.
        self.assertEqual(prior[0]["role"], "user")
        self.assertIn("SUMMARY: user picked Chrome", prior[0]["content"])
        self.assertEqual(prior[1]["role"], "assistant")
        self.assertEqual(len(prior), 2 + DEFAULT_KEEP_RECENT_MESSAGES)
        # History now: kept tail + the new exchange.
        self.assertEqual(len(self.b._text_history), DEFAULT_KEEP_RECENT_MESSAGES + 2)
        self.assertEqual(self.b._text_history[-2]["content"], "open Chrome")
        self.assertEqual(self.b._text_history[-1]["content"], "canned reply")
        # Stats + hook events.
        self.assertEqual(self.b._compactor.compactions, 1)
        self.assertFalse(self.b._compactor.quality_degraded)
        self.assertEqual(
            [e for e, _ in self.events],
            ["session:compact:before", "session:compact:after"],
        )
        after = dict(self.events[1][1])
        self.assertTrue(after["compacted"])
        self.assertEqual(after["droppedMessages"], 4)
        self.assertGreater(after["tokensSaved"], 0)

    def test_mercury_under_budget_does_not_compact(self):
        self.b._text_history = _history(2, chars_each=100)
        res = self.b._run_inception_task("hi")
        self.assertTrue(res["ok"], res)
        self.assertTrue(self._wait_until(lambda: self.b._task_cancel is None))
        self.assertEqual(self.summary_calls, [])
        self.assertEqual(len(self.run_calls), 1)
        self.assertEqual(self.run_calls[0]["prior_history"], _history(2, chars_each=100))
        self.assertEqual(self.events, [])
        self.assertEqual(self.b._compactor.compactions, 0)

    def test_mercury_summarizer_failure_degrades_but_turn_completes(self):
        self._seed_long_history()
        self.summary_raises = True
        res = self.b._run_inception_task("open Chrome")
        self.assertTrue(res["ok"], res)
        self.assertTrue(self._wait_until(lambda: self.b._task_cancel is None))
        self.assertEqual(len(self.run_calls), 1)
        prior = self.run_calls[0]["prior_history"]
        self.assertIn("Degraded compaction", prior[0]["content"])
        self.assertEqual(self.b._compactor.compactions, 1)
        self.assertTrue(self.b._compactor.quality_degraded)
        after = dict(self.events[1][1])
        self.assertTrue(after["compacted"])
        self.assertTrue(after["qualityDegraded"])
        # The reply still landed in history.
        self.assertEqual(self.b._text_history[-1]["content"], "canned reply")

    def test_telegram_reads_compacted_history(self):
        self._seed_long_history()
        reply = self.b._telegram_execute_prompt("status check")
        self.assertEqual(reply, "canned reply")
        self.assertEqual(len(self.summary_calls), 1)
        self.assertEqual(len(self.run_calls), 1)
        prior = self.run_calls[0]["prior_history"]
        self.assertIn("SUMMARY: user picked Chrome", prior[0]["content"])
        self.assertEqual(len(prior), 2 + DEFAULT_KEEP_RECENT_MESSAGES)
        self.assertEqual(self.b._compactor.compactions, 1)

    def test_compaction_never_breaks_the_turn(self):
        # Even a compactor that throws outright must not break Mercury.
        # (The patch stays up until the worker thread finishes — the
        # Mercury run happens on a background thread, so a ``with``
        # block here would exit before the worker even starts.)
        self._seed_long_history()
        comp_patch = patch.object(
            self.b._compactor, "needs_compaction", side_effect=RuntimeError("boom")
        )
        comp_patch.start()
        try:
            res = self.b._run_inception_task("open Chrome")
            self.assertTrue(res["ok"], res)
            self.assertTrue(self._wait_until(lambda: self.b._task_cancel is None))
        finally:
            comp_patch.stop()
        self.assertEqual(len(self.run_calls), 1)
        # Full uncompacted history went through (8 seeded messages).
        self.assertEqual(len(self.run_calls[0]["prior_history"]), 8)


if __name__ == "__main__":
    unittest.main()
