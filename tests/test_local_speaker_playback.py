"""Local speaker playback wiring (Run 14, roadmap #1 follow-up — Run 13
limitation (4)).

Run 13 found the gap: `PcAudioEngine` opens an output stream but nothing
ever feeds it — Gemini's voice only reached the dashboard tab in the
browser. Worse, `audio_engine.start()` was never called in the live
session at all (only the /api/audio/test probe used the engine). This run
wires it:

- `PcAudioEngine.start_output()` — output-only start. The browser mic
  owns input; starting the full engine would feed the PC mic into Gemini
  alongside the browser mic (two live inputs interleaved).
- `app.on_audio` feeds every Gemini PCM chunk to the local speakers
  (when the `local_speaker_playback` setting is on); `on_interrupted`
  flushes the local queue so a barged-in turn's tail doesn't play over
  the new turn; the output stream starts with the session and stops
  with it (stop_session already called `audio_engine.stop()`).
- `_local_speaker_active()` (setting on AND output stream open) is
  broadcast in state/snapshot so the dashboard can suppress its own
  browser playback of the same PCM — the WS server is loopback-only,
  so the browser is always on this PC and playing both would double
  the voice. If the engine fails to start, the flag stays False and
  browser playback carries on (no silent sessions).
- The speaker amplitude meter also flows in output-only mode: before
  this run `speaker_amp` was only updated from the mic callback, so
  with no input stream it would have stayed 0 forever.

`sounddevice` has no PortAudio system library on this Linux box, so the
tests install a fake `sounddevice` module (streams, device catalog) in
setUpModule and evict it — plus `audio_engine` and `app`, which bind to
it — in tearDownModule, so later test files still see the baseline
behaviour (real sounddevice missing -> OSError, as before).
"""
import json
import os
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

import numpy as np

from src.voice.gemini_live import PcSettings


# ---------------------------------------------------------------- fake sd

class _FakeInputStream:
    def __init__(self, *args, **kwargs):
        _FAKE["input_streams"].append(self)

    def start(self):
        raise AssertionError("input stream must never start in output-only mode")

    def stop(self):
        pass

    def close(self):
        pass


class _FakeOutputStream:
    def __init__(self, device=None, samplerate=24000, channels=1,
                 dtype="int16", blocksize=1024, latency="high",
                 callback=None, **kwargs):
        self.device = device
        self.samplerate = samplerate
        self.callback = callback
        self.started = False
        self.stopped = False
        self.closed = False
        _FAKE["output_streams"].append(self)

    def start(self):
        if _FAKE["output_start_raises"]:
            raise RuntimeError("no speaker device")
        self.started = True

    def stop(self):
        self.stopped = True

    def close(self):
        self.closed = True

    def drain(self, frames):
        """Drive the PortAudio callback once, return what it wrote."""
        out = np.zeros((frames, 1), dtype=np.int16)
        if self.callback is not None:
            self.callback(out, frames, None, None)
        return out[:, 0].copy()


_FAKE_DEVICES = [
    {"name": "Microphone Array", "hostapi": 0, "default_samplerate": 48000,
     "max_input_channels": 1, "max_output_channels": 0},
    {"name": "Speakers", "hostapi": 0, "default_samplerate": 48000,
     "max_input_channels": 0, "max_output_channels": 2},
]

_FAKE = {
    "input_streams": [],
    "output_streams": [],
    "output_start_raises": False,
}


def _install_fake_sounddevice():
    stub = types.ModuleType("sounddevice")
    stub.query_hostapis = lambda: [
        {"name": "Windows WASAPI", "default_input_device": 0,
         "default_output_device": 1}
    ]
    stub.query_devices = lambda: list(_FAKE_DEVICES)
    stub.InputStream = _FakeInputStream
    stub.OutputStream = _FakeOutputStream
    sys.modules["sounddevice"] = stub
    return stub


def setUpModule():
    for name in ("src.app", "src.voice.audio_engine", "app", "audio_engine"):
        sys.modules.pop(name, None)
    _install_fake_sounddevice()
    # Imported here (not at module top) so audio_engine binds to the fake.
    global PcAudioEngine, list_audio_devices
    from src.voice.audio_engine import PcAudioEngine as _Eng
    from src.voice.audio_engine import list_audio_devices as _lad

    PcAudioEngine = _Eng
    list_audio_devices = _lad


def tearDownModule():
    for name in ("src.app", "src.voice.audio_engine", "app", "audio_engine", "sounddevice"):
        sys.modules.pop(name, None)


def _make_engine():
    mic_chunks = []
    amps = []
    eng = PcAudioEngine(
        on_mic_chunk=lambda b: mic_chunks.append(b),
        on_amplitude=lambda m, s: amps.append((m, s)),
    )
    return eng, mic_chunks, amps


def _loud_pcm24k(n=2400, level=10000):
    return np.full(n, level, dtype=np.int16).tobytes()


class TestLocalSpeakerSettingsParsing(unittest.TestCase):
    def test_defaults(self):
        s = PcSettings()
        self.assertIs(s.local_speaker_playback, True)

    def test_old_settings_json_gets_default(self):
        # Settings saved before Run 14 have no such key.
        s = PcSettings.from_dict({"output_device": "auto"})
        self.assertIs(s.local_speaker_playback, True)

    def test_explicit_false_survives(self):
        s = PcSettings.from_dict({"local_speaker_playback": False})
        self.assertIs(s.local_speaker_playback, False)

    def test_round_trip(self):
        s = PcSettings(local_speaker_playback=False)
        back = PcSettings.from_dict(s.to_dict())
        self.assertIs(back.local_speaker_playback, False)
        self.assertIn("local_speaker_playback", s.to_dict())


class TestStartOutput(unittest.TestCase):
    def setUp(self):
        _FAKE["input_streams"].clear()
        _FAKE["output_streams"].clear()
        _FAKE["output_start_raises"] = False

    def test_start_output_opens_only_the_speaker(self):
        eng, _, _ = _make_engine()
        eng.start_output()
        self.assertTrue(eng._running)
        self.assertEqual(len(_FAKE["input_streams"]), 0)
        self.assertEqual(len(_FAKE["output_streams"]), 1)
        stream = _FAKE["output_streams"][0]
        self.assertTrue(stream.started)
        # WASAPI device: first try is its 48k default rate, so the
        # 24k Gemini PCM is resampled 2x on the way out.
        self.assertEqual(eng._out_samplerate, 48000)
        self.assertEqual(eng.active_output_label, "Speakers [Windows WASAPI]")
        eng.stop()

    def test_start_output_is_idempotent(self):
        eng, _, _ = _make_engine()
        eng.start_output()
        first = _FAKE["output_streams"][0]
        eng.start_output()
        self.assertEqual(len(_FAKE["output_streams"]), 1)
        self.assertIs(eng._out_stream, first)
        eng.stop()

    def test_play_before_start_is_a_noop(self):
        eng, _, _ = _make_engine()
        eng.play_audio_chunk(_loud_pcm24k())
        self.assertEqual(eng._out_total_samples, 0)
        self.assertFalse(eng._running)

    def test_played_chunk_reaches_the_callback_resampled(self):
        eng, _, _ = _make_engine()
        eng.start_output()
        eng.play_audio_chunk(_loud_pcm24k())
        # 2400 samples @24k -> 4800 @48k queued.
        self.assertEqual(eng._out_total_samples, 4800)
        stream = _FAKE["output_streams"][0]
        out = stream.drain(1024)
        # Constant 10000 input survives the 2x resampler unchanged.
        self.assertTrue(np.all(out == 10000))
        self.assertEqual(eng._out_total_samples, 4800 - 1024)
        eng.stop()

    def test_flush_clears_queue_and_callback_goes_silent(self):
        eng, _, _ = _make_engine()
        eng.start_output()
        eng.play_audio_chunk(_loud_pcm24k())
        eng.flush_playback()
        self.assertEqual(eng._out_total_samples, 0)
        stream = _FAKE["output_streams"][0]
        out = stream.drain(1024)
        self.assertTrue(np.all(out == 0))
        eng.stop()

    def test_stop_closes_stream_and_play_after_stop_is_noop(self):
        eng, _, _ = _make_engine()
        eng.start_output()
        stream = _FAKE["output_streams"][0]
        eng.stop()
        self.assertFalse(eng._running)
        self.assertTrue(stream.stopped)
        self.assertTrue(stream.closed)
        self.assertIsNone(eng._out_stream)
        self.assertEqual(eng.active_output_label, "")
        eng.play_audio_chunk(_loud_pcm24k())
        self.assertEqual(eng._out_total_samples, 0)

    def test_start_output_failure_leaves_engine_stopped(self):
        _FAKE["output_start_raises"] = True
        eng, _, _ = _make_engine()
        with self.assertRaises(RuntimeError):
            eng.start_output()
        self.assertFalse(eng._running)
        self.assertIsNone(eng._out_stream)
        self.assertEqual(eng.active_output_label, "")

    def test_speaker_amp_flows_without_a_mic(self):
        # Before this run speaker_amp only updated from the mic callback,
        # so an output-only engine would have reported 0 forever.
        eng, _, amps = _make_engine()
        eng.start_output()
        eng.play_audio_chunk(_loud_pcm24k())
        stream = _FAKE["output_streams"][0]
        stream.drain(1024)
        self.assertTrue(amps, "on_amplitude was never called")
        mic, spk = amps[-1]
        self.assertEqual(mic, 0.0)
        self.assertGreater(spk, 0.5)
        eng.stop()

    def test_muted_mic_reports_zero_but_speaker_amp_still_flows(self):
        eng, mic_chunks, amps = _make_engine()
        eng.start_output()
        eng.set_muted(True)
        loud = np.full((960, 1), 8000, dtype=np.int16)
        eng._mic_callback(loud, 960, None, None)
        self.assertEqual(mic_chunks, [])
        self.assertTrue(amps)
        self.assertEqual(amps[-1][0], 0.0)
        eng.set_muted(False)
        eng._mic_callback(loud, 960, None, None)
        self.assertEqual(len(mic_chunks), 1)
        self.assertEqual(len(mic_chunks[0]), 960 * 2)
        eng.stop()


class TestAppLocalSpeakerWiring(unittest.TestCase):
    """Backend wiring: session start/stop, on_audio, interrupt, settings."""

    def setUp(self):
        _FAKE["input_streams"].clear()
        _FAKE["output_streams"].clear()
        _FAKE["output_start_raises"] = False
        # Never touch the real Gemini API or the real .env key:
        # save_settings() re-applies env overrides, which would put
        # the REAL api key back into the test settings — a session
        # thread that then runs the real run_session connects to
        # Google for real (Run 15 diagnosis: that thread's on_setup
        # screenshot imports mss -> ldconfig Popen, which a later
        # test's global Popen mock records and its assert trips on).
        self._env_patch = patch("src.voice.gemini_live.get_env_overrides", return_value={})
        self._env_patch.start()
        self._app_env_patch = patch("src.app.get_env_overrides", return_value={})
        self._app_env_patch.start()
        from src.app import RosePcBackend

        self.backend = RosePcBackend(http_port=18773, ws_port=18774)
        self.b = self.backend
        self.b._refresh_env_settings = lambda: None  # keep test api key
        self.b.settings.api_key = "test-key"
        self.broadcasts = []
        self.logs = []
        self.b._broadcast = lambda msg: self.broadcasts.append(msg)
        self.b._broadcast_state = lambda: self.broadcasts.append(
            {"type": "state", "localSpeakerActive": self.b._local_speaker_active()}
        )
        self.b._append_log = lambda who, text, kind="chat": self.logs.append(
            (who, text, kind)
        )
        # Fake dashboard tab that owns the audio.
        class _FakeWsClient:
            def __init__(self, client_id):
                self.id = client_id

        self.client = _FakeWsClient("c1")
        self.b._ws_clients.add(self.client)
        # Never touch the real Gemini API.
        async def _noop_run(*args, **kwargs):
            return None

        self._run_patch = patch.object(
            self.b.live_client, "run_session", _noop_run
        )
        self._run_patch.start()
        # Record (don't actually send) browser-bound PCM.
        self.sent_to_browser = []
        self._bytes_patch = patch.object(
            self.b, "_broadcast_bytes",
            lambda data: self.sent_to_browser.append(data),
        )
        self._bytes_patch.start()

    def tearDown(self):
        # Join the session thread BEFORE stopping the run_session
        # patch: the thread looks run_session up when it first runs,
        # and if it runs after the patch is gone it starts a REAL
        # Gemini session in a lingering thread (see the setUp note).
        # Joining here forces the lookup under the patch; the noop
        # exits at once, so the join is fast.
        try:
            self.backend.stop_all()
        except Exception:
            pass
        thread = self.b._session_thread
        if thread is not None:
            thread.join(timeout=5)
        self._bytes_patch.stop()
        self._run_patch.stop()
        self._env_patch.stop()
        self._app_env_patch.stop()

    def _start(self):
        res = self.b.start_session("c1")
        self.assertTrue(res["ok"], res)
        return res

    def test_session_start_opens_local_speakers(self):
        self._start()
        self.assertTrue(self.b.audio_engine._running)
        self.assertEqual(len(_FAKE["output_streams"]), 1)
        self.assertEqual(len(_FAKE["input_streams"]), 0)
        self.assertTrue(self.b._local_speaker_active())
        self.assertTrue(
            any("Local speakers active" in t for _, t, _ in self.logs)
        )
        # State broadcast tells the dashboard to suppress browser audio.
        states = [m for m in self.broadcasts if m.get("type") == "state"]
        self.assertTrue(states)
        self.assertIs(states[-1]["localSpeakerActive"], True)

    def test_on_audio_feeds_local_speakers_and_browser(self):
        self._start()
        self.b.live_client.on_audio_out(_loud_pcm24k())
        self.assertEqual(self.b.audio_engine._out_total_samples, 4800)
        self.assertEqual(len(self.sent_to_browser), 1)
        stream = _FAKE["output_streams"][0]
        out = stream.drain(1024)
        self.assertTrue(np.all(out == 10000))

    def test_interrupted_flushes_local_queue(self):
        self._start()
        self.b.live_client.on_audio_out(_loud_pcm24k())
        self.assertGreater(self.b.audio_engine._out_total_samples, 0)
        self.b.live_client.on_interrupted()
        self.assertEqual(self.b.audio_engine._out_total_samples, 0)
        self.assertIn({"type": "audio_flush"}, self.broadcasts)
        stream = _FAKE["output_streams"][0]
        self.assertTrue(np.all(stream.drain(512) == 0))

    def test_stop_session_stops_engine_and_clears_flag(self):
        self._start()
        self.b.stop_session()
        self.assertFalse(self.b.audio_engine._running)
        self.assertFalse(self.b._local_speaker_active())

    def test_setting_off_means_browser_only(self):
        self.b.settings = PcSettings.from_dict(
            {**self.b.settings.to_dict(), "local_speaker_playback": False}
        )
        self._start()
        self.assertFalse(self.b.audio_engine._running)
        self.assertFalse(self.b._local_speaker_active())
        self.b.live_client.on_audio_out(_loud_pcm24k())
        self.assertEqual(self.b.audio_engine._out_total_samples, 0)
        # Browser path untouched.
        self.assertEqual(len(self.sent_to_browser), 1)

    def test_speaker_start_failure_keeps_session_browser_only(self):
        _FAKE["output_start_raises"] = True
        self._start()
        self.assertFalse(self.b.audio_engine._running)
        self.assertFalse(self.b._local_speaker_active())
        self.assertTrue(
            any("Local speakers unavailable" in t for _, t, _ in self.logs)
        )
        self.b.live_client.on_audio_out(_loud_pcm24k())
        self.assertEqual(len(self.sent_to_browser), 1)

    def test_save_settings_toggles_speakers_live(self):
        self._start()
        tmp = tempfile.mkdtemp()
        paths = {"root": tmp, "settings_path": os.path.join(tmp, "settings.json")}
        with patch("src.app.get_workspace_paths", return_value=paths):
            off = PcSettings.from_dict(
                {**self.b.settings.to_dict(), "local_speaker_playback": False}
            )
            self.b.save_settings(off)
            self.assertFalse(self.b.audio_engine._running)
            self.assertFalse(self.b._local_speaker_active())
            with open(paths["settings_path"], encoding="utf-8") as f:
                self.assertIs(json.load(f)["local_speaker_playback"], False)

            on = PcSettings.from_dict(
                {**self.b.settings.to_dict(), "local_speaker_playback": True}
            )
            self.b.save_settings(on)
            self.assertTrue(self.b.audio_engine._running)
            self.assertTrue(self.b._local_speaker_active())
            with open(paths["settings_path"], encoding="utf-8") as f:
                self.assertIs(json.load(f)["local_speaker_playback"], True)

    def test_snapshot_carries_local_speaker_flag(self):
        self._start()
        snap = self.b.get_snapshot()
        self.assertIs(snap["localSpeakerActive"], True)
        self.b.stop_session()
        snap = self.b.get_snapshot()
        self.assertIs(snap["localSpeakerActive"], False)


if __name__ == "__main__":
    unittest.main()
