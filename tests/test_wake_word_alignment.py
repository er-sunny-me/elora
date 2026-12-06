"""Wake-word multi-alignment scoring (Run 8, roadmap #6 follow-up).

Run 7 measured that a borderline phrase's score swings with chunk-grid
alignment: c_pos_4 peaked at 0.244 at its recorded alignment but 0.48-0.61
at 10-60ms shifts — a +/-0.35 swing from alignment luck alone, so the
phrase triggered ~3/4 of the time depending on where it landed on the
80ms chunk grid.

The fix runs a second feature stream half a chunk (40ms) offset from the
main grid and scores max(main, offset) every frame, so the worst-case
misalignment is 20ms instead of 40ms. Measured on the verified test set
(immediate feed + trailing audio, the realistic streaming condition):
positives 4/6 -> 5/6 (only c_pos_2, the 0.05 model miss, remains),
false-triggers 2/8 unchanged (Ross/Rosie — model confusion, not
alignment), and c_pos_4 now triggers at every sub-chunk shift.

These tests pin that behaviour with scripted fake ONNX sessions (fast,
hermetic) plus the real model on X's verified test set.
"""
import os
import unittest
import wave

import numpy as np

from src.voice.wake_word import (
    CHUNK_SAMPLES,
    EMB_DIM,
    FEAT_FRAMES,
    MEL_BINS,
    OFFSET_SAMPLES,
    WakeWordDetector,
)

TESTSET = os.path.expanduser("~/workspace/wakeword/testset")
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


class _CountingArraySession(_FakeArraySession):
    """_FakeArraySession that counts run() calls."""

    def __init__(self, output):
        super().__init__(output)
        self.calls = 0

    def run(self, _output_names, _inputs):
        self.calls += 1
        return super().run(_output_names, _inputs)


class _FakeAlignWakeSession:
    """Wake-model session with separate scripts per alignment.

    The detector calls the session twice per scored chunk (main, then
    offset) when multi_align is on, once per chunk when it is off —
    `calls_per_chunk` must match the detector under test. Call k of a
    chunk returns main_script[k] for the main alignment and
    off_script[k] for the offset one."""

    def __init__(self, main_script, off_script=None, calls_per_chunk=2):
        self._main = list(main_script)
        self._off = list(off_script) if off_script is not None else list(main_script)
        self._calls_per_chunk = calls_per_chunk
        self._idx = 0
        self.calls = 0

    def run(self, _output_names, _inputs):
        chunk = self._idx // self._calls_per_chunk
        align = self._idx % self._calls_per_chunk
        script = self._main if align == 0 else self._off
        score = script[chunk] if chunk < len(script) else 0.0
        self._idx += 1
        self.calls += 1
        return [np.array([[score]], dtype=np.float32)]


def make_detector(threshold=0.5, confirm_ramp=0.15, rose_main=None,
                  rose_off=None, jarvis_main=None, jarvis_off=None,
                  cooldown_sec=0.0, multi_align=True):
    det = WakeWordDetector(
        models_dir="/nonexistent", threshold=threshold, mode="both",
        cooldown_sec=cooldown_sec, confirm_ramp=confirm_ramp,
        multi_align=multi_align,
    )
    det._loaded = True  # bypass real model loading; sessions are faked
    det._mel_sess = _FakeArraySession(np.zeros((1, 16, MEL_BINS), dtype=np.float32))
    det._emb_sess = _FakeArraySession(np.zeros((1, EMB_DIM), dtype=np.float32))
    cpc = 2 if multi_align else 1
    det._wake_sessions = {
        "Hey Jarvis": (_FakeAlignWakeSession(jarvis_main or [], jarvis_off,
                                            calls_per_chunk=cpc), "jarvis_in"),
        "Hey Rose": (_FakeAlignWakeSession(rose_main or [], rose_off,
                                          calls_per_chunk=cpc), "rose_in"),
    }
    det._prime_with_silence()
    return det


def feed_chunks(det, n):
    """Feed n chunks of silence; returns the trigger dict or None."""
    return det.feed_pcm16k(np.zeros(n * CHUNK_SAMPLES, dtype=np.int16).tobytes())


class TestMultiAlignmentFake(unittest.TestCase):
    def test_offset_only_phrase_triggers(self):
        # Main alignment stays cold, offset alignment sees the phrase:
        # the trigger must come from the offset stream.
        det = make_detector(rose_main=[0.0, 0.1, 0.0],
                            rose_off=[0.0, 0.3, 0.9])
        self.assertIsNone(feed_chunks(det, 1))  # both cold
        self.assertIsNone(feed_chunks(det, 1))  # offset 0.3: ramp, no peak yet
        trig = feed_chunks(det, 1)               # offset 0.9 peak, ramp_prev
        self.assertIsNotNone(trig)
        self.assertEqual(trig["word"], "Hey Rose")
        self.assertEqual(trig["score"], 0.9)
        self.assertEqual(trig["confirmed_by"], "ramp_prev")
        self.assertEqual(trig["alignment"], "offset")

    def test_max_of_alignments_wins(self):
        # Main sees the phrase better than offset: trigger reports main.
        det = make_detector(rose_main=[0.3, 0.9],
                            rose_off=[0.1, 0.2])
        feed_chunks(det, 1)
        trig = feed_chunks(det, 1)
        self.assertIsNotNone(trig)
        self.assertEqual(trig["score"], 0.9)
        self.assertEqual(trig["alignment"], "main")

    def test_offset_only_spike_still_suppressed(self):
        # A lone hot frame on the offset alignment with cold neighbours
        # is a spike, not a phrase — the ramp guard works on max scores.
        det = make_detector(rose_main=[0.0, 0.0],
                            rose_off=[0.9, 0.0])
        self.assertIsNone(feed_chunks(det, 1))  # offset 0.9: pending
        self.assertIsNone(feed_chunks(det, 1))  # cold: pending expires
        self.assertEqual(det.stats["triggers"], 0)
        self.assertEqual(det.stats["suppressed_spikes"], 1)

    def test_offset_queue_is_half_chunk_delayed(self):
        # Feed one chunk of distinctive samples: the offset pipeline's
        # chunk is [640 zeros + first 640 samples], so after advancing,
        # its pcm_context tail holds samples 160..640 while the main
        # pipeline's holds 800..1280 of the same chunk.
        det = make_detector(rose_main=[0.0], rose_off=[0.0])
        chunk = np.arange(CHUNK_SAMPLES, dtype=np.int16)
        det.feed_pcm16k(chunk.tobytes())
        np.testing.assert_array_equal(
            det._pipe._pcm_context, chunk[800:1280].astype(np.float32))
        np.testing.assert_array_equal(
            det._pipe_off._pcm_context, chunk[160:640].astype(np.float32))

    def test_priming_covers_both_pipelines(self):
        # Priming runs 16 silent chunks through EACH pipeline (mel +
        # embedding each), and marks the warmup complete.
        det = WakeWordDetector(models_dir="/nonexistent", threshold=0.5,
                               mode="both", cooldown_sec=0.0, confirm_ramp=0.15)
        det._loaded = True
        mel = _CountingArraySession(np.zeros((1, 16, MEL_BINS), dtype=np.float32))
        emb = _CountingArraySession(np.zeros((1, EMB_DIM), dtype=np.float32))
        det._mel_sess = mel
        det._emb_sess = emb
        det._prime_with_silence()
        self.assertEqual(det._warmup, FEAT_FRAMES)
        self.assertEqual(mel.calls, 2 * FEAT_FRAMES)
        self.assertEqual(emb.calls, 2 * FEAT_FRAMES)

    def test_reset_re_seeds_offset_queue(self):
        det = make_detector(rose_main=[0.0], rose_off=[0.0])
        feed_chunks(det, 5)
        # Chunk-aligned input leaves exactly the half-chunk delay buffered.
        self.assertEqual(len(det._pcm_queue_off), OFFSET_SAMPLES)
        # A partial chunk stays buffered on top of the delay.
        det.feed_pcm16k(np.zeros(100, dtype=np.int16).tobytes())
        self.assertEqual(len(det._pcm_queue_off), OFFSET_SAMPLES + 100)
        det.reset()
        self.assertEqual(len(det._pcm_queue_off), OFFSET_SAMPLES)
        self.assertTrue(np.all(det._pcm_queue_off == 0))
        self.assertTrue(np.all(det._pipe_off._feat_buffer == 0))
        # reset() re-primes: the fake mel session returns 0, so the mel
        # buffer holds uniform primed silence ((0 / 10) + 2), not the
        # pre-prime 1.0 fill.
        self.assertTrue(np.all(det._pipe_off._mel_buffer == 2.0))
        self.assertEqual(det._warmup, FEAT_FRAMES)

    def test_multi_align_off_scores_main_only(self):
        # With the flag off the wake session is called once per chunk and
        # an offset-only phrase never triggers; a main phrase still does.
        det = make_detector(rose_main=[0.0, 0.0], rose_off=[0.3, 0.9],
                            multi_align=False)
        feed_chunks(det, 1)
        self.assertIsNone(feed_chunks(det, 1))
        self.assertEqual(det._wake_sessions["Hey Rose"][0].calls, 2)
        self.assertIsNone(det._pipe_off)
        # The offset queue must not grow when the offset stream is off.
        self.assertEqual(len(det._pcm_queue_off), OFFSET_SAMPLES)

        det = make_detector(rose_main=[0.3, 0.9], rose_off=[0.0, 0.0],
                            multi_align=False)
        feed_chunks(det, 1)
        trig = feed_chunks(det, 1)
        self.assertIsNotNone(trig)
        self.assertEqual(trig["alignment"], "main")

    def test_pending_carries_alignment(self):
        # Peak on the offset stream, confirmed by the NEXT frame's ramp:
        # the trigger reports the peak's alignment, not the confirming
        # frame's.
        det = make_detector(rose_main=[0.0, 0.0, 0.0],
                            rose_off=[0.9, 0.3, 0.0])
        self.assertIsNone(feed_chunks(det, 1))  # offset 0.9: pending
        trig = feed_chunks(det, 1)               # offset 0.3 confirms
        self.assertIsNotNone(trig)
        self.assertEqual(trig["score"], 0.9)
        self.assertEqual(trig["confirmed_by"], "ramp_next")
        self.assertEqual(trig["alignment"], "offset")


def _real_models_available():
    try:
        return WakeWordDetector().is_available()
    except Exception:
        return False


@unittest.skipUnless(_real_models_available(),
                     "onnxruntime + wake models not available on this machine")
class TestMultiAlignmentRealModel(unittest.TestCase):
    def _load(self, name):
        path = os.path.join(TESTSET, name)
        if not os.path.exists(path):
            # The verified real-mic test set is a private local fixture
            # (~/workspace/wakeword/testset) that is intentionally not in
            # the repo. A fresh clone must SKIP these tests, not error.
            self.skipTest(f"real wake testset file not present: {path}")
        with wave.open(path, "rb") as w:
            self.assertEqual(w.getframerate(), 16000)
            return np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16)

    def _feed(self, det, audio, trailing_chunks=13, lead_samples=0):
        """Feed audio chunk by chunk with trailing silence (real
        streaming: audio keeps flowing after the phrase)."""
        if lead_samples:
            audio = np.concatenate([np.zeros(lead_samples, dtype=np.int16), audio])
        audio = np.concatenate([audio, np.zeros(trailing_chunks * CHUNK_SAMPLES,
                                                dtype=np.int16)])
        rem = len(audio) % CHUNK_SAMPLES
        if rem:
            audio = np.concatenate([audio, np.zeros(CHUNK_SAMPLES - rem, dtype=np.int16)])
        for i in range(0, len(audio), CHUNK_SAMPLES):
            r = det.feed_pcm16k(audio[i:i + CHUNK_SAMPLES].tobytes())
            if r is not None:
                return r
        return None

    def _det(self, **kw):
        kw.setdefault("threshold", 0.45)
        kw.setdefault("mode", "hey_rose")
        kw.setdefault("cooldown_sec", 0.0)
        kw.setdefault("confirm_ramp", 0.15)
        return WakeWordDetector(**kw)

    def test_c_pos_4_triggers_without_leading_pad(self):
        # The headline fix: at its recorded alignment c_pos_4 peaked at
        # 0.244 on the main grid and never triggered; the offset grid
        # peaks at 0.522 and triggers.
        trig = self._feed(self._det(), self._load("c_pos_4.wav"))
        self.assertIsNotNone(trig, "c_pos_4 must trigger with multi-alignment")
        self.assertEqual(trig["word"], "Hey Rose")
        self.assertEqual(trig["alignment"], "offset")

    def test_c_pos_4_triggers_at_every_sub_chunk_shift(self):
        # Alignment luck is gone: the phrase triggers no matter where it
        # lands inside the 80ms chunk grid.
        for shift in (0, 160, 320, 480, 640, 960):
            trig = self._feed(self._det(), self._load("c_pos_4.wav"),
                              lead_samples=shift)
            self.assertIsNotNone(trig, f"c_pos_4 must trigger at shift {shift}")

    def test_c_pos_4_misses_with_multi_align_off(self):
        # The flag reproduces the old behaviour: same audio, main grid
        # only, c_pos_4 misses — proving the fix is the second alignment.
        trig = self._feed(self._det(multi_align=False), self._load("c_pos_4.wav"))
        self.assertIsNone(trig)
        # Control: a phrase the main grid already caught still triggers.
        trig = self._feed(self._det(multi_align=False), self._load("c_pos_1.wav"))
        self.assertIsNotNone(trig)

    def test_full_testset_after_fix(self):
        # Measured result on the verified test set (immediate feed +
        # trailing audio): 5/6 positives (only c_pos_2, the 0.05 model
        # miss, remains) and 2/8 false-triggers (Ross/Rosie — model
        # confusion, unchanged by alignment).
        pos = ["c_pos_1.wav", "c_pos_2.wav", "c_pos_3.wav",
               "c_pos_4.wav", "c_pos_5.wav", "c_pos_hi.wav"]
        neg = [f"c_neg_{i}.wav" for i in range(1, 9)]
        tp = sum(bool(self._feed(self._det(), self._load(p))) for p in pos)
        fp = sum(bool(self._feed(self._det(), self._load(n))) for n in neg)
        self.assertEqual(tp, 5, "5/6 positives expected after the fix")
        self.assertEqual(fp, 2, "2/8 false-triggers (Ross/Rosie) expected")

    def test_silence_stays_quiet_with_two_alignments(self):
        # The offset stream must not invent scores: 5s of silence stays
        # quiet on both alignments.
        det = self._det()
        self.assertIsNone(self._feed(det, np.zeros(62 * CHUNK_SAMPLES, dtype=np.int16),
                                     trailing_chunks=0))
        self.assertEqual(det.stats["triggers"], 0)
        self.assertLess(det.last_scores.get("Hey Rose", 1.0), 0.01)


if __name__ == "__main__":
    unittest.main()
