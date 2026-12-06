"""Wake-word settings in Settings/UI (Run 9, roadmap #6 follow-up).

Run 8 left `confirm_ramp` (the false-positive guard bar) and
`multi_align` (multi-alignment scoring) as constructor-only knobs with
hard-coded defaults — X could not tune them without editing code. This
run wires both through PcSettings (persisted in settings.json) and the
web Settings panel, and makes them apply live via save_settings.

The tricky part is the live multi_align toggle: turning it on mid-stream
must create + silence-prime the offset pipeline and re-seed its queue as
the main stream delayed by exactly OFFSET_SAMPLES, or the offset grid
would score garbage / a misaligned stream. These tests pin that, plus
the settings parsing — including the deliberate-0 trap: `confirm_ramp=0`
means "guard off" and must survive from_dict, unlike the old
`float(... or default)` pattern which would have turned it into 0.15.
"""
import json
import os
import tempfile
import unittest
from unittest.mock import patch

import numpy as np

from src.voice.gemini_live import PcSettings
from src.voice.wake_word import (
    CHUNK_SAMPLES,
    EMB_DIM,
    FEAT_FRAMES,
    MEL_BINS,
    OFFSET_SAMPLES,
    WakeWordDetector,
)


class _FakeInput:
    def __init__(self, name):
        self.name = name


class _FakeArraySession:
    """Mel / embedding session: returns a fixed array every run."""

    def __init__(self, output):
        self._output = output

    def get_inputs(self):
        return [_FakeInput("in")]

    def run(self, _output_names, _inputs):
        return [self._output]


class _CountingArraySession(_FakeArraySession):
    def __init__(self, output):
        super().__init__(output)
        self.calls = 0

    def run(self, _output_names, _inputs):
        self.calls += 1
        return super().run(_output_names, _inputs)


class _ToggleWakeSession:
    """Wake-model session that follows the detector's alignment mode.

    The test flips `dual` in sync with set_multi_align: in single mode
    each call is one chunk's main score; in dual mode calls alternate
    main/offset for the same chunk. Scores come from per-alignment
    scripts, so an offset-only phrase can be scripted."""

    def __init__(self, main_script, off_script):
        self._main = list(main_script)
        self._off = list(off_script)
        self.dual = False
        self._chunk = 0
        self._calls_in_chunk = 0

    def get_inputs(self):
        return [_FakeInput("in")]

    def run(self, _output_names, _inputs):
        if self.dual:
            align = self._calls_in_chunk % 2
            script = self._main if align == 0 else self._off
            score = script[self._chunk] if self._chunk < len(script) else 0.0
            self._calls_in_chunk += 1
            if self._calls_in_chunk == 2:
                self._calls_in_chunk = 0
                self._chunk += 1
        else:
            score = self._main[self._chunk] if self._chunk < len(self._main) else 0.0
            self._chunk += 1
        return [np.array([[score]], dtype=np.float32)]


def make_detector(threshold=0.5, confirm_ramp=0.15, rose_main=None,
                  rose_off=None, cooldown_sec=0.0, multi_align=True,
                  counting=False):
    det = WakeWordDetector(
        models_dir="/nonexistent", threshold=threshold, mode="hey_rose",
        cooldown_sec=cooldown_sec, confirm_ramp=confirm_ramp,
        multi_align=multi_align,
    )
    det._loaded = True  # bypass real model loading; sessions are faked
    mel_cls = _CountingArraySession if counting else _FakeArraySession
    emb_cls = _CountingArraySession if counting else _FakeArraySession
    det._mel_sess = mel_cls(np.zeros((1, 16, MEL_BINS), dtype=np.float32))
    det._emb_sess = emb_cls(np.zeros((1, EMB_DIM), dtype=np.float32))
    det._wake_sessions = {
        "Hey Rose": (_ToggleWakeSession(rose_main or [], rose_off or []), "rose_in"),
    }
    det._prime_with_silence()
    return det


def feed_chunks(det, n):
    return det.feed_pcm16k(np.zeros(n * CHUNK_SAMPLES, dtype=np.int16).tobytes())


class TestWakeWordSettingsParsing(unittest.TestCase):
    def test_defaults(self):
        s = PcSettings()
        self.assertEqual(s.wake_word_confirm_ramp, 0.15)
        self.assertIs(s.wake_word_multi_align, True)

    def test_old_settings_json_gets_defaults(self):
        # Settings saved before Run 9 have neither key.
        s = PcSettings.from_dict({"wake_word_threshold": 0.5, "wake_word_mode": "both"})
        self.assertEqual(s.wake_word_confirm_ramp, 0.15)
        self.assertIs(s.wake_word_multi_align, True)

    def test_explicit_zero_ramp_survives(self):
        # 0 means "guard off" — the old `float(... or 0.15)` pattern
        # would have silently turned it into 0.15.
        s = PcSettings.from_dict({"wake_word_confirm_ramp": 0})
        self.assertEqual(s.wake_word_confirm_ramp, 0.0)
        s = PcSettings.from_dict({"wake_word_confirm_ramp": 0.0})
        self.assertEqual(s.wake_word_confirm_ramp, 0.0)

    def test_ramp_clamped_and_garbage_falls_back(self):
        self.assertEqual(PcSettings.from_dict({"wake_word_confirm_ramp": 2.0}).wake_word_confirm_ramp, 0.9)
        self.assertEqual(PcSettings.from_dict({"wake_word_confirm_ramp": -0.5}).wake_word_confirm_ramp, 0.0)
        self.assertEqual(PcSettings.from_dict({"wake_word_confirm_ramp": "abc"}).wake_word_confirm_ramp, 0.15)
        self.assertEqual(PcSettings.from_dict({"wake_word_confirm_ramp": None}).wake_word_confirm_ramp, 0.15)
        self.assertEqual(PcSettings.from_dict({"wake_word_confirm_ramp": "0.4"}).wake_word_confirm_ramp, 0.4)

    def test_multi_align_parsed(self):
        self.assertIs(PcSettings.from_dict({"wake_word_multi_align": False}).wake_word_multi_align, False)
        self.assertIs(PcSettings.from_dict({"wake_word_multi_align": True}).wake_word_multi_align, True)
        self.assertIs(PcSettings.from_dict({}).wake_word_multi_align, True)

    def test_round_trip_preserves_zero_and_false(self):
        s = PcSettings(wake_word_confirm_ramp=0.0, wake_word_multi_align=False)
        back = PcSettings.from_dict(s.to_dict())
        self.assertEqual(back.wake_word_confirm_ramp, 0.0)
        self.assertIs(back.wake_word_multi_align, False)
        # And the keys are actually persisted (not dropped by to_dict).
        self.assertIn("wake_word_confirm_ramp", s.to_dict())
        self.assertIn("wake_word_multi_align", s.to_dict())


class TestSetMultiAlign(unittest.TestCase):
    def test_enable_mid_stream_creates_primed_offset_pipe(self):
        det = make_detector(multi_align=False, counting=True)
        self.assertIsNone(det._pipe_off)
        # Leave a partial chunk in the main queue (720 samples).
        det.feed_pcm16k(np.zeros(2000, dtype=np.int16).tobytes())
        self.assertEqual(len(det._pcm_queue), 720)
        mel_calls = det._mel_sess.calls
        emb_calls = det._emb_sess.calls

        det.set_multi_align(True)

        self.assertIsNotNone(det._pipe_off)
        # Offset queue = half-chunk of silence + the main queue contents.
        self.assertEqual(len(det._pcm_queue_off), OFFSET_SAMPLES + 720)
        np.testing.assert_array_equal(det._pcm_queue_off[:OFFSET_SAMPLES], np.zeros(OFFSET_SAMPLES, dtype=np.int16))
        np.testing.assert_array_equal(det._pcm_queue_off[OFFSET_SAMPLES:], det._pcm_queue)
        # Priming ran 16 silent chunks through the NEW pipeline only.
        self.assertEqual(det._mel_sess.calls - mel_calls, FEAT_FRAMES)
        self.assertEqual(det._emb_sess.calls - emb_calls, FEAT_FRAMES)

    def test_enable_is_idempotent(self):
        det = make_detector(multi_align=False, counting=True)
        det.set_multi_align(True)
        pipe_off = det._pipe_off
        mel_calls = det._mel_sess.calls
        det.set_multi_align(True)
        self.assertIs(det._pipe_off, pipe_off)
        self.assertEqual(det._mel_sess.calls, mel_calls)

    def test_disable_drops_pipe_and_resets_queue(self):
        det = make_detector(multi_align=True)
        self.assertIsNotNone(det._pipe_off)
        det.set_multi_align(False)
        self.assertIsNone(det._pipe_off)
        self.assertEqual(len(det._pcm_queue_off), OFFSET_SAMPLES)
        np.testing.assert_array_equal(det._pcm_queue_off, np.zeros(OFFSET_SAMPLES, dtype=np.int16))
        # Feeding chunks while disabled must not grow the offset queue.
        feed_chunks(det, 5)
        self.assertEqual(len(det._pcm_queue_off), OFFSET_SAMPLES)

    def test_enable_before_load_only_sets_flag(self):
        det = WakeWordDetector(models_dir="/nonexistent", multi_align=False)
        det._loaded = True
        det._mel_sess = _FakeArraySession(np.zeros((1, 16, MEL_BINS), dtype=np.float32))
        det._emb_sess = _FakeArraySession(np.zeros((1, EMB_DIM), dtype=np.float32))
        det._wake_sessions = {}
        det.set_multi_align(True)
        self.assertIs(det.multi_align, True)
        self.assertIsNone(det._pipe_off)  # no _pipe yet: nothing to prime
        self.assertTrue(det._ensure_pipelines())
        self.assertIsNotNone(det._pipe_off)

    def test_offset_only_phrase_misses_disabled_triggers_enabled(self):
        # Main scores are all 0; offset scores peak 0.9 (neighbours 0.2,
        # so the ramp guard confirms it) at chunk 9 — after the 6 chunks
        # the disabled phase consumes, so the peak is still ahead when
        # multi-align is switched on.
        off = [0.0] * 8 + [0.2, 0.9, 0.2] + [0.0] * 3
        det = make_detector(rose_main=[0.0] * 14, rose_off=off, multi_align=False)
        det._wake_sessions["Hey Rose"][0].dual = False
        self.assertIsNone(feed_chunks(det, 6))

        det.set_multi_align(True)
        det._wake_sessions["Hey Rose"][0].dual = True
        trig = feed_chunks(det, 6)
        self.assertIsNotNone(trig)
        self.assertEqual(trig["word"], "Hey Rose")
        self.assertEqual(trig["alignment"], "offset")

    def test_reset_after_toggle_keeps_new_mode(self):
        det = make_detector(multi_align=False)
        det.set_multi_align(True)
        det.reset()
        self.assertIsNotNone(det._pipe_off)
        det.set_multi_align(False)
        det.reset()
        self.assertIsNone(det._pipe_off)
        self.assertEqual(len(det._pcm_queue_off), OFFSET_SAMPLES)


class TestSaveSettingsAppliesWakeTuning(unittest.TestCase):
    def test_save_settings_applies_ramp_and_multi_align_live(self):
        # app.py imports audio_engine -> sounddevice -> PortAudio, which
        # has no system library on this Linux box (a pre-existing gap:
        # test_agent_workflows / test_approval_levels don't collect here
        # for the same reason). Stub it: save_settings never touches
        # audio, the stub only unblocks the import chain. On Windows the
        # real sounddevice imports fine and no stub is installed.
        try:
            import sounddevice  # noqa: F401
        except Exception:
            import sys
            import types

            stub = types.ModuleType("sounddevice")
            stub.InputStream = object
            stub.OutputStream = object
            sys.modules["sounddevice"] = stub
        from src.app import RosePcBackend

        b = RosePcBackend(http_port=18771, ws_port=18772)
        tmp = tempfile.mkdtemp()
        paths = {"root": tmp, "settings_path": os.path.join(tmp, "settings.json")}
        with patch("src.app.get_workspace_paths", return_value=paths), \
                patch.object(b, "_broadcast", lambda *a, **k: None), \
                patch.object(b, "_broadcast_state", lambda *a, **k: None):
            updated = PcSettings.from_dict({
                **b.settings.to_dict(),
                "wake_word_confirm_ramp": 0.4,
                "wake_word_multi_align": False,
            })
            b.save_settings(updated)
            self.assertEqual(b.wake_detector.confirm_ramp, 0.4)
            self.assertIs(b.wake_detector.multi_align, False)
            # Persisted to disk with the new keys.
            with open(paths["settings_path"], encoding="utf-8") as f:
                saved = json.load(f)
            self.assertEqual(saved["wake_word_confirm_ramp"], 0.4)
            self.assertIs(saved["wake_word_multi_align"], False)

            # Re-enable: flag flips back without a restart.
            updated = PcSettings.from_dict({
                **b.settings.to_dict(),
                "wake_word_confirm_ramp": 0.0,
                "wake_word_multi_align": True,
            })
            b.save_settings(updated)
            self.assertEqual(b.wake_detector.confirm_ramp, 0.0)
            self.assertIs(b.wake_detector.multi_align, True)


if __name__ == "__main__":
    unittest.main()
