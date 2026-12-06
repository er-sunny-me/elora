"""Wake-word false-positive guard: ramp confirmation.

The guard (wake_word.WakeWordDetector.confirm_ramp) only fires a trigger
when a frame crossing `threshold` has a neighbouring frame (previous, or the
next one if the previous was cold) scoring >= confirm_ramp for the SAME word.
Measured on the verified test set, a genuine phrase ramps up/down
(neighbours 0.1-0.9); a transient noise spike is one hot frame with ~0.001
neighbours. These tests pin that behaviour with scripted fake ONNX sessions
(fast, hermetic) plus the real models on X's verified wav fixtures
(tests/fixtures/wake_*.wav — copies of ~/workspace/wakeword/
test_positive.wav / test_negative.wav).
"""
import os
import unittest
import wave

import numpy as np

from src.voice.wake_word import CHUNK_SAMPLES, EMB_DIM, MEL_BINS, WakeWordDetector

FIXTURES = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures")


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


class _FakeWakeSession:
    """Wake-model session: returns one scripted score per scored chunk.

    Since Run 8 the detector scores each chunk twice (main + half-chunk
    offset alignment), so two run() calls belong to one chunk — both see
    the same scripted score (script[idx // 2])."""

    def __init__(self, script):
        self._script = list(script)
        self._idx = 0

    def run(self, _output_names, _inputs):
        score = self._script[self._idx // 2] if self._idx // 2 < len(self._script) else 0.0
        self._idx += 1
        return [np.array([[score]], dtype=np.float32)]


def make_detector(threshold=0.5, confirm_ramp=0.15, rose_script=None,
                  jarvis_script=None, cooldown_sec=0.0):
    det = WakeWordDetector(
        models_dir="/nonexistent", threshold=threshold, mode="both",
        cooldown_sec=cooldown_sec, confirm_ramp=confirm_ramp,
    )
    det._loaded = True  # bypass real model loading; sessions are faked
    det._mel_sess = _FakeArraySession(np.zeros((1, 16, MEL_BINS), dtype=np.float32))
    det._emb_sess = _FakeArraySession(np.zeros((1, EMB_DIM), dtype=np.float32))
    det._wake_sessions = {
        "Hey Jarvis": (_FakeWakeSession(jarvis_script or []), "jarvis_in"),
        "Hey Rose": (_FakeWakeSession(rose_script or []), "rose_in"),
    }
    return det


def feed_chunks(det, n):
    """Feed n chunks of silence; returns the trigger dict or None."""
    return det.feed_pcm16k(np.zeros(n * CHUNK_SAMPLES, dtype=np.int16).tobytes())


def warm_up(det):
    # Since Run 7 the detector primes its buffers with silence at load, so
    # it scores from the first chunk — there is no 16-chunk warmup to feed
    # through anymore. Priming runs only mel/embedding (no wake scoring),
    # so the scripted wake scores stay untouched for the test.
    det._prime_with_silence()


class TestRampGuard(unittest.TestCase):
    def test_single_frame_spike_suppressed(self):
        # One hot frame (0.9) with cold neighbours on both sides: spike.
        det = make_detector(rose_script=[0.9, 0.0])
        warm_up(det)
        self.assertIsNone(feed_chunks(det, 1))  # hot frame: pending, no trigger
        self.assertIsNone(feed_chunks(det, 1))  # cold frame: pending expires
        self.assertEqual(det.stats["triggers"], 0)
        self.assertEqual(det.stats["suppressed_spikes"], 1)

    def test_ramp_before_peak_confirms_immediately(self):
        # 0.3 then 0.9: rising ramp, trigger on the peak frame itself.
        det = make_detector(rose_script=[0.3, 0.9])
        warm_up(det)
        self.assertIsNone(feed_chunks(det, 1))
        trig = feed_chunks(det, 1)
        self.assertIsNotNone(trig)
        self.assertEqual(trig["word"], "Hey Rose")
        self.assertEqual(trig["score"], 0.9)
        self.assertEqual(trig["confirmed_by"], "ramp_prev")
        self.assertEqual(det.stats["triggers"], 1)

    def test_ramp_after_peak_confirms_on_next_frame(self):
        # 0.9 then 0.3: peak first, falling ramp confirms one frame later.
        det = make_detector(rose_script=[0.9, 0.3])
        warm_up(det)
        self.assertIsNone(feed_chunks(det, 1))  # peak: pending, no trigger yet
        trig = feed_chunks(det, 1)
        self.assertIsNotNone(trig)
        self.assertEqual(trig["word"], "Hey Rose")
        self.assertEqual(trig["score"], 0.9)  # trigger reports the peak frame
        self.assertEqual(trig["confirmed_by"], "ramp_next")
        self.assertEqual(det.stats["suppressed_spikes"], 0)

    def test_guard_off_is_old_single_frame_behaviour(self):
        det = make_detector(confirm_ramp=0, rose_script=[0.9])
        warm_up(det)
        trig = feed_chunks(det, 1)
        self.assertIsNotNone(trig)
        self.assertEqual(trig["confirmed_by"], "guard_off")

    def test_ramp_bar_boundary(self):
        # Neighbour exactly at the ramp bar confirms; just below does not.
        det = make_detector(rose_script=[0.15, 0.9])
        warm_up(det)
        feed_chunks(det, 1)
        self.assertIsNotNone(feed_chunks(det, 1))

        det = make_detector(rose_script=[0.14, 0.9, 0.0])
        warm_up(det)
        feed_chunks(det, 1)
        self.assertIsNone(feed_chunks(det, 1))  # pending, prev too cold
        self.assertIsNone(feed_chunks(det, 1))  # next frame cold: spike
        self.assertEqual(det.stats["suppressed_spikes"], 1)

    def test_pending_for_other_label_does_not_confirm(self):
        # Rose spikes (pending), then Jarvis goes hot: Rose's pending dies
        # unconfirmed, Jarvis pends on its own, then its ramp confirms it.
        det = make_detector(rose_script=[0.9, 0.0, 0.0, 0.0],
                            jarvis_script=[0.0, 0.9, 0.3, 0.0])
        warm_up(det)
        self.assertIsNone(feed_chunks(det, 1))  # Rose 0.9: pending
        self.assertIsNone(feed_chunks(det, 1))  # Jarvis 0.9: Rose suppressed, Jarvis pending
        trig = feed_chunks(det, 1)               # Jarvis 0.3 confirms Jarvis
        self.assertIsNotNone(trig)
        self.assertEqual(trig["word"], "Hey Jarvis")
        self.assertEqual(det.stats["triggers"], 1)
        self.assertEqual(det.stats["suppressed_spikes"], 1)

    def test_cooldown_still_applies_after_trigger(self):
        det = make_detector(rose_script=[0.3, 0.9, 0.3, 0.9, 0.3, 0.0],
                            cooldown_sec=10.0)
        warm_up(det)
        feed_chunks(det, 1)                      # 0.3 ramp
        self.assertIsNotNone(feed_chunks(det, 1))  # 0.9 triggers
        self.assertEqual(det.stats["triggers"], 1)
        # Since Run 7 the trigger no longer wipes the buffers (the cooldown
        # already blocks a re-trigger from the phrase tail), so the second
        # genuine-looking phrase scores immediately — no warmup to feed —
        # but the cooldown still blocks the trigger.
        feed_chunks(det, 1)                      # 0.3 ramp
        self.assertIsNone(feed_chunks(det, 1))   # 0.9 confirms, cooldown blocks
        self.assertEqual(det.stats["triggers"], 1)
        # A confirmed-but-cooldown-blocked phrase is NOT a suppressed spike.
        feed_chunks(det, 1)                      # 0.3
        feed_chunks(det, 1)                      # 0.0
        self.assertEqual(det.stats["suppressed_spikes"], 0)

    def test_reset_clears_pending_candidate(self):
        det = make_detector(rose_script=[0.9, 0.0, 0.9])
        warm_up(det)
        self.assertIsNone(feed_chunks(det, 1))  # 0.9: pending
        det.reset()                              # pending dropped silently
        warm_up(det)
        self.assertIsNone(feed_chunks(det, 1))  # 0.0: nothing pending
        self.assertIsNone(feed_chunks(det, 1))  # 0.9: pending again, no trigger
        self.assertEqual(det.stats["triggers"], 0)
        self.assertEqual(det.stats["suppressed_spikes"], 0)


def _real_models_available():
    try:
        return WakeWordDetector().is_available()
    except Exception:
        return False


@unittest.skipUnless(_real_models_available(),
                     "onnxruntime + wake models not available on this machine")
class TestRampGuardRealModel(unittest.TestCase):
    def _feed_wav(self, det, filename):
        path = os.path.join(FIXTURES, filename)
        with wave.open(path, "rb") as w:
            self.assertEqual(w.getframerate(), 16000)
            audio = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16)
        pad = np.zeros(16000, dtype=np.int16)  # 1s silence each side
        audio = np.concatenate([pad, audio, pad])
        trig = None
        for i in range(0, len(audio), CHUNK_SAMPLES):
            r = det.feed_pcm16k(audio[i:i + CHUNK_SAMPLES].tobytes())
            if r is not None:
                trig = r
                break
        return trig

    def test_real_positive_triggers_with_ramp_guard(self):
        det = WakeWordDetector(threshold=0.45, mode="both", cooldown_sec=0.0,
                               confirm_ramp=0.15)
        trig = self._feed_wav(det, "wake_positive.wav")
        self.assertIsNotNone(trig, "real 'Hey Rose' must trigger")
        self.assertEqual(trig["word"], "Hey Rose")
        self.assertIn(trig["confirmed_by"], ("ramp_prev", "ramp_next"))
        self.assertEqual(det.stats["triggers"], 1)

    def test_real_positive_triggers_with_stricter_ramp(self):
        # Score curve 0.203, 0.707, 0.736, ... — even a 0.4 ramp bar still
        # confirms via the frame after the peak.
        det = WakeWordDetector(threshold=0.45, mode="both", cooldown_sec=0.0,
                               confirm_ramp=0.4)
        trig = self._feed_wav(det, "wake_positive.wav")
        self.assertIsNotNone(trig)
        self.assertEqual(trig["confirmed_by"], "ramp_next")

    def test_real_positive_blocked_by_very_high_ramp(self):
        # Ramp bar 0.8 is above every neighbour of the peak (max 0.736):
        # the guard must refuse — this bounds the guard's useful range.
        det = WakeWordDetector(threshold=0.45, mode="both", cooldown_sec=0.0,
                               confirm_ramp=0.8)
        trig = self._feed_wav(det, "wake_positive.wav")
        self.assertIsNone(trig)
        self.assertGreater(det.stats["suppressed_spikes"], 0)

    def test_real_negative_never_triggers(self):
        det = WakeWordDetector(threshold=0.45, mode="both", cooldown_sec=0.0,
                               confirm_ramp=0.15)
        trig = self._feed_wav(det, "wake_negative.wav")
        self.assertIsNone(trig)
        self.assertEqual(det.stats["suppressed_spikes"], 0)


if __name__ == "__main__":
    unittest.main()
