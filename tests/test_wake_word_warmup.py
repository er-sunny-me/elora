"""Wake-word warmup blind window (Run 7, roadmap #6 follow-up).

Before this fix the detector skipped scoring for the first 16 chunks
(~1.28s) after start, after every trigger (buffers were wiped), and after
every reset() — so a "Hey Rose" spoken right after the listener started
was ALWAYS missed. Measured on the verified test set with immediate feed
(no leading silence): old code caught 0/6 positives.

The fix mirrors reference openWakeWord, whose preprocessor fills its
feature buffer with blank-data embeddings at construction and scores from
the first frame: Elora now primes mel/feature buffers with silence
embeddings at load and at reset(), and a trigger no longer wipes the
buffers (the 3s cooldown already blocks a re-trigger from the phrase
tail; the buffers flush themselves within 16 chunks < cooldown).

These tests pin that behaviour with scripted fake ONNX sessions (fast,
hermetic) plus the real models on X's verified wav fixture
(tests/fixtures/wake_positive.wav — fed with NO leading pad, only trailing
silence, which is what real streaming looks like: audio keeps flowing
after the phrase, so the peak lands a few chunks past the phrase end).
"""
import os
import time
import unittest
import wave

import numpy as np

from src.voice.wake_word import CHUNK_SAMPLES, EMB_DIM, FEAT_FRAMES, MEL_BINS, WakeWordDetector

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
    det._prime_with_silence()
    return det


def feed_chunks(det, n):
    """Feed n chunks of silence; returns the trigger dict or None."""
    return det.feed_pcm16k(np.zeros(n * CHUNK_SAMPLES, dtype=np.int16).tobytes())


class TestWarmupPriming(unittest.TestCase):
    def test_prime_does_not_score_wake_model(self):
        # Priming runs only mel/embedding — the wake sessions are never
        # called, so no scripted score is consumed and nothing triggers.
        det = make_detector(rose_script=[0.9, 0.0])
        self.assertEqual(det._wake_sessions["Hey Rose"][0]._idx, 0)
        self.assertEqual(det.stats["triggers"], 0)
        self.assertEqual(det._warmup, FEAT_FRAMES)

    def test_scores_from_first_chunk_after_prime(self):
        # No 16-chunk warmup to feed: the very first chunk can trigger.
        det = make_detector(rose_script=[0.3, 0.9])
        self.assertIsNone(feed_chunks(det, 1))  # 0.3 ramp
        trig = feed_chunks(det, 1)               # 0.9 peak
        self.assertIsNotNone(trig)
        self.assertEqual(trig["word"], "Hey Rose")
        self.assertEqual(trig["confirmed_by"], "ramp_prev")

    def test_no_blind_window_after_trigger(self):
        # The trigger no longer wipes the buffers: a second phrase scores
        # immediately afterwards (cooldown 0 here, so it triggers again).
        det = make_detector(rose_script=[0.3, 0.9, 0.3, 0.9], cooldown_sec=0.0)
        feed_chunks(det, 1)                       # 0.3 ramp
        self.assertIsNotNone(feed_chunks(det, 1))  # 0.9 triggers (#1)
        self.assertEqual(det.stats["triggers"], 1)
        feed_chunks(det, 1)                       # 0.3 ramp, no warmup fed
        self.assertIsNotNone(feed_chunks(det, 1))  # 0.9 triggers (#2)
        self.assertEqual(det.stats["triggers"], 2)

    def test_cooldown_blocks_immediate_retrigger_without_warmup(self):
        # Same setup, but with the real 3s cooldown: the second phrase
        # confirms and is dropped quietly — no re-trigger, no spike count.
        det = make_detector(rose_script=[0.3, 0.9, 0.3, 0.9, 0.3, 0.0],
                            cooldown_sec=10.0)
        feed_chunks(det, 1)
        self.assertIsNotNone(feed_chunks(det, 1))
        self.assertEqual(det.stats["triggers"], 1)
        feed_chunks(det, 1)                       # 0.3 ramp
        self.assertIsNone(feed_chunks(det, 1))   # 0.9 confirms, cooldown blocks
        self.assertEqual(det.stats["triggers"], 1)
        self.assertEqual(det.stats["suppressed_spikes"], 0)

    def test_reset_re_primes_and_clears_cooldown(self):
        # After reset() the detector scores from the first chunk again, and
        # a cooldown left over from before the reset no longer swallows a
        # phrase spoken right after a stop/start.
        det = make_detector(rose_script=[0.3, 0.9, 0.3, 0.9], cooldown_sec=10.0)
        feed_chunks(det, 1)
        self.assertIsNotNone(feed_chunks(det, 1))  # trigger #1
        self.assertEqual(det.stats["triggers"], 1)
        det.reset()
        self.assertEqual(det._warmup, FEAT_FRAMES)
        self.assertEqual(det._last_trigger_ts, 0.0)
        feed_chunks(det, 1)                       # 0.3 ramp
        self.assertIsNotNone(feed_chunks(det, 1))  # trigger #2, not blocked
        self.assertEqual(det.stats["triggers"], 2)


def _real_models_available():
    try:
        return WakeWordDetector().is_available()
    except Exception:
        return False


@unittest.skipUnless(_real_models_available(),
                     "onnxruntime + wake models not available on this machine")
class TestWarmupRealModel(unittest.TestCase):
    def _load_fixture(self, filename):
        path = os.path.join(FIXTURES, filename)
        with wave.open(path, "rb") as w:
            self.assertEqual(w.getframerate(), 16000)
            return np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16)

    def _feed(self, det, audio, trailing_chunks=13):
        """Feed audio chunk by chunk with trailing silence (real streaming:
        audio keeps flowing after the phrase). Returns the trigger or None.
        All fed audio is an exact multiple of CHUNK_SAMPLES, so no partial
        chunk ever shifts the alignment mid-test."""
        audio = np.concatenate([audio, np.zeros(trailing_chunks * CHUNK_SAMPLES,
                                                dtype=np.int16)])
        self.assertEqual(len(audio) % CHUNK_SAMPLES, 0)
        for i in range(0, len(audio), CHUNK_SAMPLES):
            r = det.feed_pcm16k(audio[i:i + CHUNK_SAMPLES].tobytes())
            if r is not None:
                return r
        return None

    def test_real_positive_triggers_without_leading_pad(self):
        # The old code never triggered here: the whole 0.88s fixture sat
        # inside the 16-chunk warmup. With priming it triggers on the
        # first listen.
        det = WakeWordDetector(threshold=0.45, mode="both", cooldown_sec=0.0,
                               confirm_ramp=0.15)
        trig = self._feed(det, self._load_fixture("wake_positive.wav"))
        self.assertIsNotNone(trig, "real 'Hey Rose' at listener start must trigger")
        self.assertEqual(trig["word"], "Hey Rose")

    def test_real_positive_triggers_right_after_reset(self):
        # reset() (stop path) used to re-open the blind window too.
        det = WakeWordDetector(threshold=0.45, mode="both", cooldown_sec=0.0,
                               confirm_ramp=0.15)
        det.reset()
        trig = self._feed(det, self._load_fixture("wake_positive.wav"))
        self.assertIsNotNone(trig, "real 'Hey Rose' right after reset() must trigger")

    def test_real_silence_after_prime_never_triggers(self):
        # Priming must not invent scores: 5s of silence stays quiet.
        det = WakeWordDetector(threshold=0.45, mode="both", cooldown_sec=0.0,
                               confirm_ramp=0.15)
        self.assertIsNone(self._feed(det, np.zeros(62 * CHUNK_SAMPLES, dtype=np.int16),
                                     trailing_chunks=0))
        self.assertEqual(det.stats["triggers"], 0)
        self.assertEqual(det.stats["suppressed_spikes"], 0)
        self.assertLess(det.last_scores.get("Hey Rose", 1.0), 0.01)

    def test_real_second_phrase_after_cooldown(self):
        # Full cycle on the real model: trigger, immediate repeat is
        # cooldown-blocked, and after the cooldown (real wall-clock time,
        # with silence flushing the buffers) the next phrase triggers.
        wav = self._load_fixture("wake_positive.wav")
        det = WakeWordDetector(threshold=0.45, mode="both", cooldown_sec=3.0,
                               confirm_ramp=0.15)
        trig1 = self._feed(det, wav)
        self.assertIsNotNone(trig1, "first phrase must trigger")
        self.assertEqual(det.stats["triggers"], 1)
        self.assertIsNone(self._feed(det, wav),
                          "immediate repeat must be cooldown-blocked")
        self.assertEqual(det.stats["triggers"], 1)
        # Flush buffers with 3.12s of silence, then wait out the wall-clock
        # cooldown (the detector is fed faster than real time in tests).
        self._feed(det, np.zeros(39 * CHUNK_SAMPLES, dtype=np.int16),
                   trailing_chunks=0)
        time.sleep(3.1)
        trig3 = self._feed(det, wav)
        self.assertIsNotNone(trig3, "phrase after cooldown must trigger again")
        self.assertEqual(det.stats["triggers"], 2)


if __name__ == "__main__":
    unittest.main()
