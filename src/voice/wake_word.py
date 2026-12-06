"""Offline ONNX wake-word detector supporting 'Hey Jarvis' and 'Hey Rose'."""
import os
import threading
import time
from typing import Dict, Optional

import numpy as np

try:
    import onnxruntime as ort
except Exception:
    ort = None

from src.core.paths import WAKEWORD_MODELS_DIR as _MODELS_DIR_STR

MODELS_DIR = _MODELS_DIR_STR

CHUNK_SAMPLES = 1280  # 80ms @ 16kHz
OFFSET_SAMPLES = CHUNK_SAMPLES // 2  # 640 — half-chunk (40ms) offset
CONTEXT_SAMPLES = 480
MEL_FRAMES = 76
MEL_BINS = 32
MEL_NEW_FRAMES = 8
EMB_DIM = 96
FEAT_FRAMES = 16


class _FeaturePipeline:
    """One mel+embedding feature stream: the rolling PCM context, mel
    buffer and 16-frame embedding buffer for a single chunk alignment.
    The detector runs two of these — the main grid and one shifted by
    OFFSET_SAMPLES — and scores both (see WakeWordDetector)."""

    def __init__(self, mel_sess, emb_sess):
        self._mel_sess = mel_sess
        self._emb_sess = emb_sess
        self._pcm_context = np.zeros(CONTEXT_SAMPLES, dtype=np.float32)
        self._mel_buffer = np.ones((MEL_FRAMES, MEL_BINS), dtype=np.float32)
        self._feat_buffer = np.zeros((FEAT_FRAMES, EMB_DIM), dtype=np.float32)

    @property
    def feat_buffer(self) -> np.ndarray:
        return self._feat_buffer

    def reset_buffers(self) -> None:
        self._pcm_context.fill(0.0)
        self._mel_buffer.fill(1.0)
        self._feat_buffer.fill(0.0)

    def advance(self, chunk: np.ndarray) -> None:
        """Run one 80ms chunk through mel + embedding stages, shifting the
        rolling buffers. No wake-model scoring happens here."""
        mel_in = np.concatenate((self._pcm_context, chunk))[None, :]
        self._pcm_context = mel_in[0, -CONTEXT_SAMPLES:].copy()

        mel_in_name = self._mel_sess.get_inputs()[0].name
        mel_out = self._mel_sess.run(None, {mel_in_name: mel_in})[0]
        new_mel = np.squeeze(mel_out).reshape(-1, MEL_BINS)[:MEL_NEW_FRAMES]
        new_mel = (new_mel / 10.0) + 2.0

        self._mel_buffer[:-MEL_NEW_FRAMES] = self._mel_buffer[MEL_NEW_FRAMES:]
        self._mel_buffer[-MEL_NEW_FRAMES:] = new_mel

        emb_in_name = self._emb_sess.get_inputs()[0].name
        emb_out = self._emb_sess.run(
            None, {emb_in_name: self._mel_buffer[None, :, :, None]}
        )[0]
        new_emb = np.squeeze(emb_out).reshape(EMB_DIM)

        self._feat_buffer[:-1] = self._feat_buffer[1:]
        self._feat_buffer[-1] = new_emb

    def prime(self) -> None:
        """Fill mel/feature buffers with silence embeddings."""
        silence = np.zeros(CHUNK_SAMPLES, dtype=np.float32)
        for _ in range(FEAT_FRAMES):
            self.advance(silence)


class WakeWordDetector:
    def __init__(
        self,
        models_dir: str = MODELS_DIR,
        threshold: float = 0.45,
        mode: str = "both",
        cooldown_sec: float = 3.0,
        confirm_ramp: float = 0.15,
        multi_align: bool = True,
    ):
        self.models_dir = models_dir
        self.threshold = float(threshold)
        self.mode = mode  # "both", "hey_jarvis", "hey_rose"
        self.cooldown_sec = float(cooldown_sec)
        # False-positive guard: a frame that crosses `threshold` only
        # triggers if a NEIGHBOURING frame (the one before it, or the next
        # one if the previous was cold) scores >= `confirm_ramp` for the
        # SAME word. Measured on the verified test set: a genuine phrase
        # ramps up/down (neighbours 0.1-0.9), while a transient noise spike
        # is one hot frame with ~0.001 neighbours. 0 disables the guard
        # (old single-frame behaviour).
        self.confirm_ramp = float(confirm_ramp)
        # Multi-alignment scoring: the wake model's score for a borderline
        # phrase swings with chunk-grid alignment (measured on c_pos_4:
        # peak 0.244 at the recorded alignment, 0.48-0.61 at 10-60ms
        # shifts — a ±0.35 swing from alignment luck alone). With this on,
        # a second feature stream runs half a chunk (40ms) offset from the
        # main grid and each frame scores max(main, offset), so the worst
        # case misalignment is 20ms instead of 40ms. Costs ~2x mel +
        # embedding + wake inference per chunk (~4ms -> ~8ms, still far
        # inside the 80ms chunk budget). False disables it (old
        # single-alignment behaviour).
        self.multi_align = bool(multi_align)

        self._lock = threading.Lock()
        self._loaded = False
        self._load_error: Optional[str] = None
        self._mel_sess = None
        self._emb_sess = None
        self._wake_sessions: Dict[str, tuple] = {}
        # One feature pipeline per alignment (created lazily once the
        # mel/embedding sessions exist); None means that alignment is off.
        self._pipe: Optional[_FeaturePipeline] = None
        self._pipe_off: Optional[_FeaturePipeline] = None

        self._pcm_queue = np.empty(0, dtype=np.int16)
        # The offset stream is the same audio delayed by half a chunk, so
        # its queue is seeded with OFFSET_SAMPLES of silence and fed the
        # same incoming PCM; both queues then consume one chunk per step
        # and the offset stream stays exactly 40ms behind in content.
        self._pcm_queue_off = np.zeros(OFFSET_SAMPLES, dtype=np.int16)
        self._warmup = 0
        self._last_trigger_ts = 0.0
        self.last_scores: Dict[str, float] = {}
        # Lifetime counters (reset() does not clear these — they describe
        # the detector, not the current audio buffers).
        self.stats: Dict[str, int] = {"triggers": 0, "suppressed_spikes": 0}
        # Guard state: previous scored frame's scores, and a threshold
        # crossing waiting one frame for its ramp confirmation.
        self._prev_scores: Dict[str, float] = {}
        self._pending: Optional[tuple] = None  # (label, score, alignment)

    def is_available(self) -> bool:
        if ort is None:
            return False
        mel = os.path.join(self.models_dir, "melspectrogram.onnx")
        emb = os.path.join(self.models_dir, "embedding_model.onnx")
        jarvis = os.path.join(self.models_dir, "hey_jarvis_v0.1.onnx")
        rose = os.path.join(self.models_dir, "hey_rose.onnx")
        return os.path.isfile(mel) and os.path.isfile(emb) and (os.path.isfile(jarvis) or os.path.isfile(rose))

    def _ensure_loaded(self) -> bool:
        if self._loaded:
            return True
        if self._load_error is not None or ort is None:
            return False
        try:
            opts = ort.SessionOptions()
            opts.intra_op_num_threads = 1
            opts.inter_op_num_threads = 1
            mel_path = os.path.join(self.models_dir, "melspectrogram.onnx")
            emb_path = os.path.join(self.models_dir, "embedding_model.onnx")
            self._mel_sess = ort.InferenceSession(mel_path, sess_options=opts, providers=["CPUExecutionProvider"])
            self._emb_sess = ort.InferenceSession(emb_path, sess_options=opts, providers=["CPUExecutionProvider"])

            for label, fname in (("Hey Jarvis", "hey_jarvis_v0.1.onnx"), ("Hey Rose", "hey_rose.onnx")):
                fpath = os.path.join(self.models_dir, fname)
                if os.path.isfile(fpath):
                    sess = ort.InferenceSession(fpath, sess_options=opts, providers=["CPUExecutionProvider"])
                    in_name = sess.get_inputs()[0].name
                    self._wake_sessions[label] = (sess, in_name)

            self._loaded = bool(self._wake_sessions)
            if self._loaded:
                # Prime the feature pipeline with silence embeddings so the
                # first real chunk scores immediately — no 16-chunk (~1.3s)
                # blind window at startup. This mirrors reference
                # openWakeWord, whose preprocessor fills its feature buffer
                # with blank-data embeddings at construction and scores from
                # the first frame (only zeroing the first few predictions).
                self._prime_with_silence()
            return self._loaded
        except Exception as e:
            self._load_error = str(e)
            return False

    def _ensure_pipelines(self) -> bool:
        """Create the feature pipeline(s) once mel/embedding sessions
        exist. No-op if already created or sessions are missing (e.g.
        load failed). Also used by tests that inject fake sessions and
        bypass _ensure_loaded."""
        if self._pipe is not None:
            return True
        if self._mel_sess is None or self._emb_sess is None:
            return False
        self._pipe = _FeaturePipeline(self._mel_sess, self._emb_sess)
        if self.multi_align:
            self._pipe_off = _FeaturePipeline(self._mel_sess, self._emb_sess)
        return True

    def set_multi_align(self, enabled: bool) -> None:
        """Live-toggle multi-alignment scoring (Settings change, no
        restart). Enabling mid-stream creates + silence-primes the offset
        pipeline and re-seeds its queue as the main stream delayed by
        OFFSET_SAMPLES, so the offset grid is exact from the next chunk.
        Disabling drops the offset pipeline and resets its queue (the
        feed loop only appends to that queue while the pipeline exists,
        so it can never grow unbounded). Enabling before load only sets
        the flag — `_ensure_pipelines` creates the offset pipeline once
        the sessions exist. Idempotent: calling it twice in a row neither
        re-creates nor re-primes the pipeline."""
        enabled = bool(enabled)
        with self._lock:
            self.multi_align = enabled
            if not enabled:
                self._pipe_off = None
                self._pcm_queue_off = np.zeros(OFFSET_SAMPLES, dtype=np.int16)
                return
            if self._pipe is None or self._pipe_off is not None:
                return
            self._pipe_off = _FeaturePipeline(self._mel_sess, self._emb_sess)
            self._pipe_off.prime()
            self._pcm_queue_off = np.concatenate((
                np.zeros(OFFSET_SAMPLES, dtype=np.int16),
                self._pcm_queue,
            ))

    def _prime_with_silence(self) -> None:
        """Fill mel/feature buffers with silence embeddings and mark the
        warmup complete, so scoring starts on the very first real chunk.
        A window of silence embeddings + real speech is exactly what the
        model sees mid-phrase in normal streaming; the ramp guard still
        suppresses single-frame spikes. No-op until sessions are loaded."""
        if not self._loaded:
            return
        if not self._ensure_pipelines():
            return
        self._pipe.prime()
        if self._pipe_off is not None:
            self._pipe_off.prime()
        self._warmup = FEAT_FRAMES

    def reset(self) -> None:
        with self._lock:
            self._pcm_queue = np.empty(0, dtype=np.int16)
            # Re-seed the offset stream's half-chunk delay.
            self._pcm_queue_off = np.zeros(OFFSET_SAMPLES, dtype=np.int16)
            if self._pipe is not None:
                self._pipe.reset_buffers()
            if self._pipe_off is not None:
                self._pipe_off.reset_buffers()
            self._warmup = 0
            self.last_scores = {}
            self._prev_scores = {}
            self._pending = None
            # A reset is a fresh listen: forget the last trigger too, so a
            # phrase spoken right after a stop/start is not swallowed by a
            # cooldown left over from before the reset.
            self._last_trigger_ts = 0.0
            # Re-prime so there is no blind window after a reset either
            # (reset is called on stop; the next listen starts scoring
            # immediately).
            self._prime_with_silence()

    def _active_labels(self) -> set:
        m = (self.mode or "both").strip().lower()
        if m == "hey_jarvis":
            return {"Hey Jarvis"}
        if m == "hey_rose":
            return {"Hey Rose"}
        return {"Hey Jarvis", "Hey Rose"}

    def feed_pcm16k(self, pcm_bytes: bytes) -> Optional[Dict[str, object]]:
        """Feed 16kHz int16 mono PCM bytes; returns wake trigger dict if detected."""
        if not pcm_bytes:
            return None
        with self._lock:
            if not self._ensure_loaded():
                return None
            if not self._ensure_pipelines():
                return None

            incoming = np.frombuffer(pcm_bytes, dtype=np.int16)
            if len(incoming) == 0:
                return None
            self._pcm_queue = np.concatenate((self._pcm_queue, incoming))
            if self._pipe_off is not None:
                # Only when the offset stream runs: otherwise this queue
                # would grow forever without ever being consumed.
                self._pcm_queue_off = np.concatenate((self._pcm_queue_off, incoming))

            triggered: Optional[Dict[str, object]] = None
            active_set = self._active_labels()

            while len(self._pcm_queue) >= CHUNK_SAMPLES:
                chunk = self._pcm_queue[:CHUNK_SAMPLES].astype(np.float32)
                self._pcm_queue = self._pcm_queue[CHUNK_SAMPLES:]
                # The offset queue always holds OFFSET_SAMPLES more than
                # the main queue, so a chunk is available here too.
                off_chunk = None
                if self._pipe_off is not None:
                    off_chunk = self._pcm_queue_off[:CHUNK_SAMPLES].astype(np.float32)
                    self._pcm_queue_off = self._pcm_queue_off[CHUNK_SAMPLES:]

                self._pipe.advance(chunk)
                if off_chunk is not None:
                    self._pipe_off.advance(off_chunk)

                if self._warmup < FEAT_FRAMES:
                    # Safety net only: buffers are primed with silence at
                    # load/reset, so this is normally already complete.
                    self._warmup += 1
                    continue

                scores: Dict[str, float] = {}
                alignments: Dict[str, str] = {}
                for label, (sess, in_name) in self._wake_sessions.items():
                    if label not in active_set:
                        continue
                    # Score both alignments, keep the better one: a phrase
                    # that falls between the main grid's windows still
                    # lands on the offset grid's windows.
                    prob = float(np.squeeze(sess.run(
                        None, {in_name: self._pipe.feat_buffer[None, :, :]})[0]))
                    align = "main"
                    if self._pipe_off is not None:
                        prob_off = float(np.squeeze(sess.run(
                            None, {in_name: self._pipe_off.feat_buffer[None, :, :]})[0]))
                        if prob_off > prob:
                            prob, align = prob_off, "offset"
                    scores[label] = round(prob, 4)
                    alignments[label] = align

                self.last_scores = scores
                now = time.monotonic()
                if scores:
                    best_label = max(scores, key=scores.get)  # type: ignore[arg-type]
                    best_score = scores[best_label]
                    confirmed_by: Optional[str] = None
                    confirmed_align: Optional[str] = None
                    # Resolve a pending threshold-crossing with this frame:
                    # the frame after the peak confirms it if the same word
                    # still scores >= confirm_ramp (rising/falling ramp).
                    if self._pending is not None:
                        p_label, p_score, p_align = self._pending
                        if scores.get(p_label, 0.0) >= self.confirm_ramp:
                            confirmed_by = "ramp_next"
                            best_label, best_score = p_label, p_score
                            confirmed_align = p_align
                        else:
                            # Lone hot frame with cold neighbours: spike.
                            self.stats["suppressed_spikes"] += 1
                        self._pending = None
                    if confirmed_by is None and best_score >= self.threshold:
                        if self.confirm_ramp <= 0:
                            confirmed_by = "guard_off"
                            confirmed_align = alignments[best_label]
                        elif self._prev_scores.get(best_label, 0.0) >= self.confirm_ramp:
                            confirmed_by = "ramp_prev"
                            confirmed_align = alignments[best_label]
                        else:
                            # Real phrase whose ramp follows the peak — wait
                            # one frame before deciding.
                            self._pending = (best_label, best_score, alignments[best_label])
                    if confirmed_by is not None:
                        if (now - self._last_trigger_ts) >= self.cooldown_sec:
                            self._last_trigger_ts = now
                            self.stats["triggers"] += 1
                            triggered = {
                                "detected": True,
                                "word": best_label,
                                "score": best_score,
                                "scores": scores,
                                "confirmed_by": confirmed_by,
                                "alignment": confirmed_align,
                            }
                            self._prev_scores = {}
                            self._pending = None
                            # Buffers are NOT wiped here: the 3s cooldown
                            # already blocks an immediate re-trigger from the
                            # phrase tail, and the buffers flush themselves
                            # within 16 chunks (1.28s < cooldown). Wiping
                            # used to re-open the 1.28s blind window after
                            # every trigger for no benefit.
                            break
                        # Confirmed but in cooldown: drop it quietly — it was
                        # a real confirmation, not a suppressed spike.
                        self._pending = None
                    self._prev_scores = scores
                else:
                    # No scores this frame (no active models): a pending
                    # candidate can never confirm.
                    if self._pending is not None:
                        self.stats["suppressed_spikes"] += 1
                        self._pending = None
                    self._prev_scores = {}

            return triggered
