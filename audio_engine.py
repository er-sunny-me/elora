from collections import deque
import threading
import time
from typing import Any, Callable, Deque, Dict, List, Optional, Tuple

import numpy as np
import sounddevice as sd

_API_PRIORITY = {
    "Windows WASAPI": 0,
    "Windows DirectSound": 1,
    "MME": 2,
}

_SKIP_VIRTUAL_KEYWORDS = (
    "steam streaming",
    "stereo mix",
    "pc speaker",
    "sound mapper",
    "primary sound",
    "oculus",
)


def _resample_int16(samples: np.ndarray, src_sr: int, dst_sr: int) -> np.ndarray:
    """Stateless int16 mono resampler (used for fixed-block mic input and tests)."""
    if src_sr == dst_sr or len(samples) == 0:
        return samples
    if src_sr > dst_sr and src_sr % dst_sr == 0:
        factor = src_sr // dst_sr
        trimmed = (len(samples) // factor) * factor
        if trimmed > 0:
            blocks = samples[:trimmed].astype(np.float32).reshape(-1, factor)
            return np.clip(np.round(blocks.mean(axis=1)), -32768, 32767).astype(np.int16)

    new_len = max(1, int(round(len(samples) * (dst_sr / float(src_sr)))))
    old_idx = np.linspace(0.0, len(samples) - 1, num=len(samples), dtype=np.float32)
    new_idx = np.linspace(0.0, len(samples) - 1, num=new_len, dtype=np.float32)
    interp = np.interp(new_idx, old_idx, samples.astype(np.float32))
    return np.clip(np.round(interp), -32768, 32767).astype(np.int16)


class ContinuousResampler:
    """Phase-continuous linear resampler across arbitrary streaming PCM chunks."""

    def __init__(self) -> None:
        self._prev_sample: Optional[float] = None
        self._frac_pos: float = 0.0

    def reset(self) -> None:
        self._prev_sample = None
        self._frac_pos = 0.0

    def process(self, samples: np.ndarray, src_sr: int, dst_sr: int) -> np.ndarray:
        if len(samples) == 0:
            return samples
        if src_sr == dst_sr:
            self._prev_sample = float(samples[-1])
            return samples

        s = samples.astype(np.float32)
        prev = float(s[0]) if self._prev_sample is None else self._prev_sample

        # Fast exact 2x path (e.g. 24kHz -> 48kHz) with seamless boundary continuity
        if dst_sr == src_sr * 2:
            out = np.empty(len(s) * 2, dtype=np.float32)
            shifted = np.empty_like(s)
            shifted[0] = prev
            shifted[1:] = s[:-1]
            out[0::2] = (shifted + s) * 0.5
            out[1::2] = s
            self._prev_sample = float(s[-1])
            return np.clip(np.round(out), -32768, 32767).astype(np.int16)

        # General phase-continuous linear interpolation across chunk boundary
        ext = np.concatenate(([prev], s))
        step = src_sr / float(dst_sr)
        # ext[0] is previous sample at t = -1, ext[1] is s[0] at t = 0 ... ext[N] is s[N-1] at t = N-1
        pos = self._frac_pos
        n_in = len(s)
        if pos >= n_in:
            self._frac_pos = pos - n_in
            self._prev_sample = float(s[-1])
            return np.empty(0, dtype=np.int16)

        count = int(np.floor((n_in - 1e-6 - pos) / step)) + 1
        positions = pos + np.arange(count, dtype=np.float64) * step
        # Shift by +1 to index into ext where t=0 maps to index 1
        idx_f = positions + 1.0
        idx0 = np.clip(np.floor(idx_f).astype(np.int64), 0, len(ext) - 2)
        frac = (idx_f - idx0).astype(np.float32)
        out = ext[idx0] * (1.0 - frac) + ext[idx0 + 1] * frac

        next_pos = pos + count * step
        self._frac_pos = float(next_pos - n_in)
        self._prev_sample = float(s[-1])
        return np.clip(np.round(out), -32768, 32767).astype(np.int16)


def list_audio_devices() -> Dict[str, List[Dict[str, Any]]]:
    """List usable input & output audio devices sorted by host API priority."""
    hostapis = sd.query_hostapis()
    inputs: List[Dict[str, Any]] = []
    outputs: List[Dict[str, Any]] = []

    for idx, dev in enumerate(sd.query_devices()):
        hname = hostapis[dev["hostapi"]]["name"]
        if hname not in _API_PRIORITY:
            continue
        name = str(dev["name"]).strip()
        label = f"{name} [{hname}]"
        rec = {
            "index": idx,
            "name": name,
            "hostapi": hname,
            "label": label,
            "defaultSamplerate": int(dev["default_samplerate"] or 48000),
            "priority": _API_PRIORITY[hname],
        }
        if dev["max_input_channels"] > 0:
            inputs.append(rec)
        if dev["max_output_channels"] > 0:
            outputs.append(rec)

    inputs.sort(key=lambda d: (d["priority"], d["index"]))
    outputs.sort(key=lambda d: (d["priority"], d["index"]))
    return {"inputs": inputs, "outputs": outputs}


def _rank_input_candidate(dev: Dict[str, Any], wasapi_default_in: int) -> Tuple[int, int]:
    name_l = dev["name"].lower()
    score = dev["priority"] * 10
    if any(bad in name_l for bad in _SKIP_VIRTUAL_KEYWORDS):
        score += 50
    if dev["index"] == wasapi_default_in:
        score -= 4
    if "microphone array" in name_l or "mic array" in name_l:
        score -= 6
    elif "headset" in name_l or "usb" in name_l:
        score -= 3
    elif "nvidia broadcast" in name_l:
        score += 2
    return (score, dev["index"])


def _rank_output_candidate(dev: Dict[str, Any], wasapi_default_out: int) -> Tuple[int, int]:
    name_l = dev["name"].lower()
    score = dev["priority"] * 10
    if any(bad in name_l for bad in _SKIP_VIRTUAL_KEYWORDS):
        score += 50
    if dev["index"] == wasapi_default_out:
        score -= 8
    if "headphones" in name_l or "speakers" in name_l:
        score -= 2
    return (score, dev["index"])


def _probe_input_rms(idx: int, sr: int) -> Tuple[bool, float]:
    try:
        block = max(256, int(sr * 0.04))
        with sd.InputStream(device=idx, samplerate=sr, channels=1, dtype="int16", blocksize=block) as st:
            data, _ = st.read(max(block, int(sr * 0.08)))
            arr = data.astype(np.float32) / 32768.0
            rms = float(np.sqrt(np.mean(arr * arr)))
            return True, rms
    except Exception:
        return False, 0.0


class PcAudioEngine:
    INPUT_SAMPLE_RATE = 16000
    OUTPUT_SAMPLE_RATE = 24000
    MIC_BLOCK_MS = 60
    # Half-duplex echo guard (Run 15): after Rose's voice stops playing
    # on the local speakers, hold the PC mic for this long — the tail
    # of her last chunk is still in the room and would otherwise be
    # fed back into Gemini as if the user said it.
    ECHO_GUARD_TAIL_S = 0.30

    def __init__(
        self,
        on_mic_chunk: Callable[[bytes], None],
        on_amplitude: Callable[[float, float], None],
    ):
        self.on_mic_chunk = on_mic_chunk
        self.on_amplitude = on_amplitude

        self._running = False
        self._muted = False
        self._in_stream: Optional[sd.InputStream] = None
        self._out_stream: Optional[sd.OutputStream] = None
        self._in_samplerate = self.INPUT_SAMPLE_RATE
        self._out_samplerate = self.OUTPUT_SAMPLE_RATE
        self.active_input_label = ""
        self.active_output_label = ""

        self._out_lock = threading.Lock()
        self._out_chunks: Deque[np.ndarray] = deque()
        self._out_offset = 0
        self._out_total_samples = 0
        self._out_prebuffering = True
        self._out_first_chunk_ts = 0.0
        self._out_resampler = ContinuousResampler()

        self._last_speaker_rms = 0.0
        self._last_speaker_ts = 0.0
        self._last_mic_rms = 0.0
        self._last_amp_emit = 0.0

    def _speaker_active(self) -> bool:
        """True while Rose's voice is playing on the local speakers, or
        finished so recently its tail is still in the room.

        Only meaningful while the output stream runs; in output-only
        sessions there is no mic callback to gate, and with the
        speakers idle the mic flows freely.
        """
        with self._out_lock:
            queued = self._out_total_samples > 0
        return queued or (time.monotonic() - self._last_speaker_ts) < self.ECHO_GUARD_TAIL_S

    def set_muted(self, muted: bool) -> None:
        self._muted = muted

    def _open_input_stream(self, preferred_label: str = "auto") -> Tuple[sd.InputStream, int, str]:
        catalog = list_audio_devices()["inputs"]
        hostapis = sd.query_hostapis()
        wasapi_def_in = -1
        for h in hostapis:
            if h["name"] == "Windows WASAPI":
                wasapi_def_in = int(h.get("default_input_device", -1))

        pref = (preferred_label or "auto").strip()
        if pref and pref.lower() != "auto":
            ordered = [d for d in catalog if d["label"] == pref or d["name"] == pref]
            ordered += [d for d in catalog if d not in ordered]
        else:
            ordered = sorted(catalog, key=lambda d: _rank_input_candidate(d, wasapi_def_in))
            working: List[Tuple[float, Dict[str, Any], int]] = []
            for cand in ordered[:5]:
                sr_try = self.INPUT_SAMPLE_RATE if cand["hostapi"] != "Windows WASAPI" else cand["defaultSamplerate"]
                ok, rms = _probe_input_rms(cand["index"], sr_try)
                if ok:
                    working.append((rms, cand, sr_try))
            if working:
                live_mics = [w for w in working if w[0] > 0.0005]
                chosen_rms, chosen_dev, chosen_sr = live_mics[0] if live_mics else working[0]
                ordered = [chosen_dev] + [d for d in ordered if d["index"] != chosen_dev["index"]]

        last_err: Optional[Exception] = None
        for cand in ordered:
            sr_order = (
                [cand["defaultSamplerate"], self.INPUT_SAMPLE_RATE, 48000, 44100]
                if cand["hostapi"] == "Windows WASAPI"
                else [self.INPUT_SAMPLE_RATE, cand["defaultSamplerate"], 48000, 44100]
            )
            for sr in dict.fromkeys(sr_order):
                if sr <= 0:
                    continue
                try:
                    blocksize = max(256, int(round(sr * (self.MIC_BLOCK_MS / 1000.0))))
                    stream = sd.InputStream(
                        device=cand["index"],
                        samplerate=sr,
                        channels=1,
                        dtype="int16",
                        blocksize=blocksize,
                        callback=self._mic_callback,
                    )
                    stream.start()
                    return stream, int(sr), cand["label"]
                except Exception as e:
                    last_err = e

        try:
            stream = sd.InputStream(
                samplerate=self.INPUT_SAMPLE_RATE,
                channels=1,
                dtype="int16",
                blocksize=960,
                callback=self._mic_callback,
            )
            stream.start()
            return stream, self.INPUT_SAMPLE_RATE, "System Default Mic"
        except Exception as e:
            raise RuntimeError(f"Could not open any microphone ({last_err or e})") from e

    def _open_output_stream(self, preferred_label: str = "auto") -> Tuple[sd.OutputStream, int, str]:
        catalog = list_audio_devices()["outputs"]
        hostapis = sd.query_hostapis()
        wasapi_def_out = -1
        for h in hostapis:
            if h["name"] == "Windows WASAPI":
                wasapi_def_out = int(h.get("default_output_device", -1))

        pref = (preferred_label or "auto").strip()
        if pref and pref.lower() != "auto":
            ordered = [d for d in catalog if d["label"] == pref or d["name"] == pref]
            ordered += [d for d in catalog if d not in ordered]
        else:
            ordered = sorted(catalog, key=lambda d: _rank_output_candidate(d, wasapi_def_out))

        last_err: Optional[Exception] = None
        for cand in ordered:
            sr_order = (
                [cand["defaultSamplerate"], self.OUTPUT_SAMPLE_RATE, 48000, 44100]
                if cand["hostapi"] == "Windows WASAPI"
                else [self.OUTPUT_SAMPLE_RATE, cand["defaultSamplerate"], 48000, 44100]
            )
            for sr in dict.fromkeys(sr_order):
                if sr <= 0:
                    continue
                try:
                    stream = sd.OutputStream(
                        device=cand["index"],
                        samplerate=sr,
                        channels=1,
                        dtype="int16",
                        blocksize=1024,
                        latency="high",
                        callback=self._out_callback,
                    )
                    stream.start()
                    return stream, int(sr), cand["label"]
                except Exception as e:
                    last_err = e

        try:
            stream = sd.OutputStream(
                samplerate=self.OUTPUT_SAMPLE_RATE,
                channels=1,
                dtype="int16",
                blocksize=1024,
                latency="high",
                callback=self._out_callback,
            )
            stream.start()
            return stream, self.OUTPUT_SAMPLE_RATE, "System Default Speaker"
        except Exception as e:
            raise RuntimeError(f"Could not open any speaker ({last_err or e})") from e

    def start_input(self, input_device: str = "auto") -> None:
        """Open only the microphone stream (no speakers).

        Used for idle wake-word listening in PC-mic mode: the engine
        hears "Hey Rose" on the PC mic while no session is live, so no
        browser tab (and no browser-mic permission) is needed to wake
        Rose. Opening the speakers here would be pointless — nothing
        plays while idle — and the mic callback's echo guard keys off
        the speaker queue, which is empty then, so chunks flow freely.
        """
        if self._running:
            return
        self._running = True

        try:
            self._in_stream, self._in_samplerate, self.active_input_label = self._open_input_stream(
                input_device
            )
        except Exception:
            self.stop()
            raise

    def start_output(self, output_device: str = "auto") -> None:
        """Open only the speaker stream (no mic).

        Used by the live session: the browser mic owns input, but
        Gemini's voice should also reach the PC speakers. Starting the
        full engine here would feed the PC mic into Gemini alongside
        the browser mic — two live inputs interleaved. Output-only
        keeps exactly one mic (browser) and one speaker path (local).
        """
        if self._running:
            return
        self._running = True
        self.flush_playback()

        try:
            self._out_stream, self._out_samplerate, self.active_output_label = self._open_output_stream(
                output_device
            )
        except Exception:
            self.stop()
            raise

    def start(self, input_device: str = "auto", output_device: str = "auto") -> None:
        if self._running:
            return
        self._running = True
        self.flush_playback()

        try:
            self._out_stream, self._out_samplerate, self.active_output_label = self._open_output_stream(
                output_device
            )
            self._in_stream, self._in_samplerate, self.active_input_label = self._open_input_stream(
                input_device
            )
        except Exception:
            self.stop()
            raise

    def _mic_callback(self, indata, frames, time_info, status) -> None:
        if not self._running:
            return
        now = time.monotonic()
        if now - self._last_speaker_ts > 0.25:
            self._last_speaker_rms = 0.0

        if self._muted:
            self._last_mic_rms = 0.0
            if now - self._last_amp_emit >= 0.065:
                self._last_amp_emit = now
                self.on_amplitude(0.0, self._last_speaker_rms)
            return

        if self._speaker_active():
            # Half-duplex echo guard (Run 15): Rose's voice is on the
            # local speakers right now, so the PC mic would hear her,
            # not the user — drop the chunk instead of feeding Gemini
            # its own voice back. The mic meter reads 0 while gated
            # (that sound is Rose, not the user). No AEC exists in the
            # sounddevice path, so this gate — not cancellation — is
            # what keeps the loop from forming. Barge-in while she
            # speaks is the trade-off: the user waits, or stops the
            # session from the dashboard.
            self._last_mic_rms = 0.0
            if now - self._last_amp_emit >= 0.055:
                self._last_amp_emit = now
                self.on_amplitude(0.0, self._last_speaker_rms)
            return

        mono = indata[:, 0] if indata.ndim > 1 else indata.reshape(-1)
        resampled = _resample_int16(mono, self._in_samplerate, self.INPUT_SAMPLE_RATE)
        if len(resampled) > 0:
            self.on_mic_chunk(resampled.tobytes())

        if now - self._last_amp_emit >= 0.055:
            self._last_amp_emit = now
            arr = resampled.astype(np.float32) / 32768.0
            rms = float(min(1.0, np.sqrt(np.mean(arr * arr)) * 4.5)) if len(arr) else 0.0
            self._last_mic_rms = rms
            self.on_amplitude(rms, self._last_speaker_rms)

    def _out_callback(self, outdata, frames, time_info, status) -> None:
        out = outdata[:, 0]
        if not self._running:
            out.fill(0)
            return

        now = time.monotonic()
        with self._out_lock:
            if self._out_total_samples == 0:
                self._out_prebuffering = True
                out.fill(0)
                return

            # Wait briefly for ~60ms cushion on a fresh turn to prevent initial chunk underruns
            min_cushion = int(self._out_samplerate * 0.06)
            if self._out_prebuffering:
                if self._out_total_samples < min_cushion and (now - self._out_first_chunk_ts) < 0.09:
                    out.fill(0)
                    return
                self._out_prebuffering = False

            written = 0
            while written < frames and self._out_chunks:
                head = self._out_chunks[0]
                avail = len(head) - self._out_offset
                take = min(frames - written, avail)
                out[written : written + take] = head[self._out_offset : self._out_offset + take]
                written += take
                self._out_offset += take
                self._out_total_samples -= take
                if self._out_offset >= len(head):
                    self._out_chunks.popleft()
                    self._out_offset = 0

            if written < frames:
                out[written:] = 0

        if written > 0:
            norm = out[:written].astype(np.float32) / 32768.0
            self._last_speaker_rms = float(min(1.0, np.sqrt(np.mean(norm * norm)) * 3.2))
            self._last_speaker_ts = now
            # The speaker meter must also flow when only the output stream
            # runs (output-only sessions have no mic callback to emit it).
            # Throttled on the shared timestamp, so mic + speaker
            # emissions together stay at ~18 Hz.
            if now - self._last_amp_emit >= 0.055:
                self._last_amp_emit = now
                self.on_amplitude(self._last_mic_rms, self._last_speaker_rms)

    def play_audio_chunk(self, pcm_bytes: bytes) -> None:
        if not self._running or not pcm_bytes:
            return
        arr = np.frombuffer(pcm_bytes, dtype=np.int16)
        if len(arr) == 0:
            return
        with self._out_lock:
            out_arr = self._out_resampler.process(arr, self.OUTPUT_SAMPLE_RATE, self._out_samplerate)
            if len(out_arr) == 0:
                return
            if self._out_total_samples == 0:
                self._out_first_chunk_ts = time.monotonic()
            self._out_chunks.append(out_arr)
            self._out_total_samples += len(out_arr)

    def flush_playback(self) -> None:
        self._last_speaker_rms = 0.0
        with self._out_lock:
            self._out_chunks.clear()
            self._out_offset = 0
            self._out_total_samples = 0
            self._out_prebuffering = True
            self._out_resampler.reset()

    def stop(self) -> None:
        if not self._running and self._in_stream is None and self._out_stream is None:
            return
        self._running = False
        self.flush_playback()
        try:
            if self._in_stream is not None:
                self._in_stream.stop()
                self._in_stream.close()
        except Exception:
            pass
        self._in_stream = None
        self.active_input_label = ""

        try:
            if self._out_stream is not None:
                self._out_stream.stop()
                self._out_stream.close()
        except Exception:
            pass
        self._out_stream = None
        self.active_output_label = ""
